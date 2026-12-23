"""Line up the subs of a set by their stars, without writing registered copies.

One transform per sub is worked out (``compute_registration``), kept in a process-wide registry
and applied when the sub is read (``formats.open_image``), so the scan, the viewer, export and the
stacked master all see the lined-up pixels.

A transform is a polynomial of degree 1 to 3 from *reference* pixel coordinates to *sub* pixel
coordinates (the direction resampling needs).  Degree 3 also follows the lens distortion and the
sky's perspective on a fixed tripod.  Pixels with no source are 0 in all channels.

Pure numpy / scipy.
"""
from __future__ import annotations

import concurrent.futures as cf
import hashlib
import json
import threading
from pathlib import Path

import numpy as np
from scipy.spatial import cKDTree

import align
import estimate
import paths as app_paths
import raw

VERSION = 1
FILE_NAME = "registration.json"
LINED_UP_PX = 1.2        # median star movement below this: already lined up (PixInsight's own reach 0.9)
NSTARS = 1200            # stars per sub for the fit
CHECK_STARS = 250        # stars per sub for the quick check
MIN_PAIRS = 15           # matched stars needed to accept a sub
MAX_ERROR_PX = 1.0       # median residual above this: not a good fit
MIN_MATCH_FRAC = 0.2     # matched share of the stars that could match (guards against chance matches)
MIN_OVERLAP = 0.4        # share of the output frame the sub must cover
CHECK_SUBS = 12          # subs looked at by the quick check, spread over the night
CHECK_THREADS = 4        # at most this many of them are held in memory at once
STRIP = 64
GRID = 32                # the polynomial is evaluated every GRID px, linear in between
THREADS = 2

# exponents (i, j) of x^i y^j, by total degree, so a lower degree is a prefix
_TERMS = [(0, 0), (1, 0), (0, 1), (2, 0), (1, 1), (0, 2), (3, 0), (2, 1), (1, 2), (0, 3)]
_NTERMS = {1: 3, 2: 6, 3: 10}


# ======================================================================================
# registry: which files are read lined up
# ======================================================================================
_REG: dict[str, dict] = {}


def _path_key(path) -> str:
    return str(Path(path).expanduser().resolve())


def active() -> bool:
    return bool(_REG)


def get(path) -> dict | None:
    if not _REG:
        return None
    return _REG.get(_path_key(path))


def set_registry(entries: dict | None):
    """Replace the whole registry ({resolved path: entry}); None or {} clears it."""
    global _REG
    _REG = dict(entries or {})


def clear():
    set_registry(None)


def entries() -> dict:
    return dict(_REG)


def entries_for(reg: dict, folder) -> dict:
    """Registry entries of a registration result for the files of `folder`."""
    folder = Path(folder)
    H, W = reg["shape"]
    out = {}
    for name, rec in reg["records"].items():
        if rec.get("ok"):
            out[_path_key(folder / name)] = {"transform": rec["transform"], "shape": [H, W], "flip": bool(reg.get("flip"))}
    return out


def identity_of(reg: dict) -> str:
    """Short hash of everything that decides the lined-up pixels."""
    d = {"shape": reg["shape"], "flip": bool(reg.get("flip")),
         "t": {n: r.get("transform") for n, r in sorted(reg["records"].items())}}
    return hashlib.sha1(json.dumps(d, sort_keys=True).encode()).hexdigest()[:16]


# ======================================================================================
# transforms
# ======================================================================================
def _basis(P: np.ndarray, deg: int, hw) -> np.ndarray:
    H, W = hw
    x, y = (P[:, 0] - W / 2) / (W / 2), (P[:, 1] - H / 2) / (W / 2)
    return np.stack([x ** i * y ** j for i, j in _TERMS[:_NTERMS[deg]]], 1)


def apply_transform(t: dict, P: np.ndarray) -> np.ndarray:
    """Reference xy (N, 2) -> sub xy."""
    P = np.asarray(P, np.float64)
    if t.get("identity"):
        return P.copy()
    return _basis(P, t["deg"], t["ref"]) @ np.asarray(t["coef"], np.float64)


def _transform(coef: np.ndarray, deg: int, hw) -> dict:
    return {"deg": int(deg), "ref": [int(hw[0]), int(hw[1])], "coef": np.asarray(coef, float).tolist()}


def _affine_transform(M: np.ndarray, hw) -> dict:
    """A 2x3 pixel matrix (align's convention) as a degree-1 transform."""
    H, W = hw
    s = W / 2
    c0 = M @ np.array([W / 2, H / 2, 1.0])
    return _transform(np.stack([c0, M[:, 0] * s, M[:, 1] * s]), 1, hw)


def _fit(A: np.ndarray, B: np.ndarray, deg: int, hw) -> tuple[dict, np.ndarray]:
    """Least squares with clipping; returns (transform, kept mask)."""
    X = _basis(A, deg, hw)
    keep = np.ones(len(A), bool)
    sol = None
    for _ in range(4):
        sol = np.linalg.lstsq(X[keep], B[keep], rcond=None)[0]
        e = np.linalg.norm(X @ sol - B, axis=1)
        new = e < max(3 * float(np.median(e[keep])), 0.5)
        if new.sum() < _NTERMS[deg] + 2:
            break
        keep = new
    return _transform(sol, deg, hw), keep


def _pairs(t: dict, A: np.ndarray, B: np.ndarray, tol: float):
    """Mutual nearest matches (index into A, index into B) within tol px."""
    fa = apply_transform(t, A)
    d, j = cKDTree(B).query(fa)
    _, i = cKDTree(fa).query(B)
    ok = (d < tol) & (i[np.minimum(j, len(B) - 1)] == np.arange(len(A)))
    return np.nonzero(ok)[0], j[ok]


def _degree_for(P: np.ndarray, hw) -> int:
    """Highest degree the number and spread of matched stars can carry."""
    H, W = hw
    cells = len(set(zip((np.clip(P[:, 0] / W, 0, .999) * 5).astype(int), (np.clip(P[:, 1] / H, 0, .999) * 4).astype(int))))
    if len(P) >= 60 and cells >= 10:
        return 3
    if len(P) >= 30 and cells >= 6:
        return 2
    return 1


def _grid(hw, nx=13, ny=9):
    H, W = hw
    gx, gy = np.meshgrid(np.linspace(0, W - 1, nx), np.linspace(0, H - 1, ny))
    return np.stack([gx.ravel(), gy.ravel()], 1)


def _inside(P: np.ndarray, hw) -> np.ndarray:
    return (P[:, 0] >= 0) & (P[:, 0] <= hw[1] - 1) & (P[:, 1] >= 0) & (P[:, 1] <= hw[0] - 1)


def _wild(t: dict, lower: dict, stars: np.ndarray, hw, src_hw) -> bool:
    """Does the polynomial do something odd away from the stars it was fitted to?"""
    G = _grid(hw)
    f, g = apply_transform(t, G), apply_transform(lower, G)
    far = cKDTree(stars).query(G)[0] > 0.12 * hw[1]
    if np.any(far & _inside(g, src_hw) & (np.linalg.norm(f - g, axis=1) > max(4.0, 0.003 * hw[1]))):   # beyond lens distortion
        return True
    dx = apply_transform(t, G + [2.0, 0]) - f
    dy = apply_transform(t, G + [0, 2.0]) - f
    det = (dx[:, 0] * dy[:, 1] - dx[:, 1] * dy[:, 0]) / 4.0
    near = det[~far] if (~far).any() else det
    med = float(np.median(near))
    return med == 0 or bool(np.any((det / med < 0.6) | (det / med > 1.6)))


def _refine(t: dict, A: np.ndarray, B: np.ndarray, hw, src_hw) -> dict | None:
    """Improve a first guess. Returns dict(transform, pairs, error, movement, overlap) or None."""
    ia = ib = None
    g = 1 if t.get("identity") else t["deg"]     # never fit a lower degree than the guess: that loses its matches
    for tol, kmax in ((16.0, g), (16.0, max(g, 2)), (8.0, 3), (4.0, 3), (2.0, 3), (2.0, 3)):
        ia, ib = _pairs(t, A, B, tol)
        if len(ia) < 12:
            return None
        deg = min(kmax, _degree_for(A[ia], hw))
        t, _ = _fit(A[ia], B[ib], deg, hw)
    ia, ib = _pairs(t, A, B, 2.0)
    if len(ia) < MIN_PAIRS:
        return None
    deg = _degree_for(A[ia], hw)
    while True:
        t, _ = _fit(A[ia], B[ib], deg, hw)
        if deg == 1:
            break
        low, _ = _fit(A[ia], B[ib], deg - 1, hw)
        if not _wild(t, low, A[ia], hw, src_hw):
            break
        deg -= 1
    ia, ib = _pairs(t, A, B, 2.0)
    if len(ia) < MIN_PAIRS:
        return None
    err = float(np.median(np.linalg.norm(apply_transform(t, A[ia]) - B[ib], axis=1)))
    possible = min(int(_inside(apply_transform(t, A), src_hw).sum()), len(B))
    overlap = float(_inside(apply_transform(t, _grid(hw, 25, 17)), src_hw).mean())
    if err > MAX_ERROR_PX or len(ia) < MIN_MATCH_FRAC * max(possible, 1):
        return None
    return {"transform": t, "stars": int(len(ia)), "error": round(err, 3), "overlap": round(overlap, 3),
            "movement": round(float(np.median(np.linalg.norm(B[ib] - A[ia], axis=1))), 2)}


def _match(A: np.ndarray, B: np.ndarray, hw, src_hw) -> np.ndarray | None:
    r = align.match_stars(A[:250], B[:250], (3, *hw), (3, *src_hw))
    return r.M() if r.ok or r.inliers >= align.MIN_INLIERS else None


def _solve(A, B, hw, src_hw, near: tuple | None) -> dict | None:
    """Fit sub stars B to reference stars A. `near` = (stars, transform) of the neighbouring sub already
    solved: its transform is the first guess; failing that the sub is matched to the neighbour, and
    failing that directly to the reference."""
    def guesses():
        if near is None:
            r = _match(A, B, hw, src_hw)
            if r is not None:
                yield _affine_transform(r, hw)
            return
        nstars, nt = near
        yield nt
        M = _match(nstars, B, src_hw, src_hw)
        if M is not None:        # neighbour -> sub after reference -> neighbour
            P = _grid(hw)
            Q = apply_transform(nt, P)
            Q = Q @ M[:, :2].T + M[:, 2]
            yield _fit(P, Q, 3, hw)[0]
        r = _match(A, B, hw, src_hw)
        if r is not None:
            yield _affine_transform(r, hw)

    for g in guesses():
        res = _refine(g, A, B, hw, src_hw)
        if res is not None:
            return res
    return None


def _chain(stars: dict, shapes: dict, order: list, A: np.ndarray, hw, start: int, cancel=None) -> dict:
    """Solve every sub against reference stars A, going outward from position `start` of `order`."""
    out = {}
    for seq in (range(start, len(order)), range(start - 1, -1, -1)):
        near = None
        if seq.step < 0 and order[start] in out and out[order[start]] is not None:
            near = (stars[order[start]], out[order[start]]["transform"])
        for i in seq:
            if cancel is not None and cancel.is_set():
                raise InterruptedError("cancelled")
            p = order[i]
            B = stars.get(p)
            if B is None or len(B) < MIN_PAIRS:
                out[p] = None
                continue
            res = _solve(A, B, hw, shapes[p], near)
            out[p] = res
            if res is not None:
                near = (B, res["transform"])
    # second try: a sub may match one that was solved after it was passed over
    again = True
    while again:
        again = False
        for i, p in enumerate(order):
            B = stars.get(p)
            if out.get(p) is not None or B is None or len(B) < MIN_PAIRS:
                continue
            if cancel is not None and cancel.is_set():
                raise InterruptedError("cancelled")
            solved = sorted((k for k, q in enumerate(order) if out.get(q) is not None), key=lambda k: abs(k - i))
            for k in [k for k in solved if k < i][:1] + [k for k in solved if k > i][:1]:
                res = _solve(A, B, hw, shapes[p], (stars[order[k]], out[order[k]]["transform"]))
                if res is not None:
                    out[p], again = res, True
                    break
    return out


# ======================================================================================
# checking and computing a registration
# ======================================================================================
def read_pixels(path, flip: bool | None = None, registered: bool = True) -> np.ndarray:
    """The pixels of a file's first image, holding nothing back: an XISF document and its image refer
    to each other, so unless the two are parted the pixels stay in memory until a garbage collection."""
    from formats import open_image
    doc = open_image(path, True if flip else None, registered=registered)
    data = doc.images[0].normalized()
    doc.images.clear()
    return data


def _stars_of(path, flip: bool, n: int):
    data = read_pixels(path, flip, registered=False)
    return align.find_stars(data, n), tuple(data.shape)


def _stars_file(path, flip: bool) -> Path:
    """Where the star list of this very file is kept (its size and time, the row order, the app)."""
    st = Path(path).stat()
    key = f"{app_paths.APP_VERSION}|{VERSION}|{raw.VERSION}|{NSTARS}|{bool(flip)}|{_path_key(path)}|{st.st_size}|{st.st_mtime_ns}"
    return app_paths.cache_dir() / "lineup" / (hashlib.sha1(key.encode()).hexdigest()[:20] + ".npz")


def stars_cached(path, flip: bool) -> bool:
    try:
        return _stars_file(path, flip).is_file()
    except OSError:
        return False


def _load_stars(f: Path):
    try:
        with np.load(f) as z:
            s, shp = z["stars"], tuple(int(v) for v in z["shape"])
        return (s, shp) if s.ndim == 2 and s.shape[1] == 2 and len(shp) == 2 else None
    except Exception:  # noqa: BLE001  missing or damaged: found again
        return None


def _save_stars(f: Path, s: np.ndarray, shp):
    try:
        f.parent.mkdir(parents=True, exist_ok=True)
        tmp = f.with_name(f"{f.stem}.{threading.get_ident()}.tmp.npz")
        np.savez(tmp, stars=s, shape=np.asarray(shp))
        tmp.replace(f)
    except OSError:
        pass             # only a convenience (disk full)


def _px(v: float) -> str:
    return f"{v:.1f}" if v < 10 else f"{v:.0f}"


def check_registered(paths, master=None, flip: bool = False, cancel=None, subs: int | None = None) -> dict:
    """Are the subs already lined up (with each other, or with the master when given)? Looks at up to
    CHECK_SUBS subs spread over the set, first, middle and last among them. Returns
    {lined_up, matched, movement, mirrored, checked, message, register}."""
    paths = [Path(p) for p in paths]
    if paths and any(raw.is_raw(p) for p in paths):       # nothing to look at: a camera does not line subs up
        to = " to the master" if master is not None else ""
        return {"lined_up": False, "matched": False, "movement": None, "mirrored": False, "checked": 0,
                "register": True, "message": f"Raw files are never lined up. The app will line them up{to}."}
    if not paths:
        return {"lined_up": True, "matched": False, "movement": None, "mirrored": False, "checked": 0,
                "register": False, "message": "No subs found."}
    idx = sorted(set(np.linspace(0, len(paths) - 1, min(subs or CHECK_SUBS, len(paths))).round().astype(int).tolist()))
    sample = [paths[i] for i in idx]
    if master is not None:
        sample = [Path(master)] + sample
    def look(p):
        if cancel is not None and cancel():
            raise InterruptedError("cancelled")
        return _stars_of(p, flip, CHECK_STARS)

    from scan import _free_ram          # here: scan imports this module
    threads = max(1, min(CHECK_THREADS, int(_free_ram() / 3e9)))      # each needs about 1 GB
    with cf.ThreadPoolExecutor(threads) as ex:
        found = list(ex.map(look, sample))
    stars, shapes = [s for s, _ in found], [shp for _, shp in found]
    usable = [i for i, s in enumerate(stars) if len(s) >= align.MIN_INLIERS]
    out = {"lined_up": True, "matched": False, "movement": None, "mirrored": False, "checked": len(sample),
           "register": False, "message": ""}
    base_ok = master is None or 0 in usable
    if len(usable) < 2 or not base_ok:
        out["lined_up"] = None
        out["message"] = ("Could not tell whether these subs are lined up (too few stars). "
                          "The app will use them as they are.")
        return out
    def compare(base):
        """(movements, how many do not match, mirrored) of the other pictures against stars[base]."""
        moves, unmatched, mirrored = [], 0, False
        for i in usable:
            if i == base:
                continue
            if cancel is not None and cancel():
                raise InterruptedError("cancelled")
            r = align.match_stars(stars[i], stars[base], shapes[i], shapes[base])
            if not r.ok:
                unmatched += 1
                continue
            M = r.M()
            d, j = cKDTree(stars[base]).query(stars[i] @ M[:, :2].T + M[:, 2])
            ok = d < 3.0
            moves.append(float(np.median(np.linalg.norm(stars[base][j[ok]] - stars[i][ok], axis=1))))
            mirrored |= bool(r.flipped)
        return moves, unmatched, mirrored

    # the first sub may be the cloudy one: judge from the picture most others agree with
    moves, unmatched, mirrored = compare(usable[0])
    if master is None:
        for b in usable[1:]:
            if unmatched <= len(moves):
                break
            m2 = compare(b)
            if len(m2[0]) > len(moves):
                moves, unmatched, mirrored = m2
    out["mirrored"] = mirrored
    out["matched"] = bool(moves)
    out["movement"] = round(max(moves), 2) if moves else None
    # one odd (cloudy) sub does not decide; more that do not match are a part of the night that moved
    allowed = max(1, (len(usable) - 1) // 8)
    out["lined_up"] = len(moves) > unmatched and unmatched <= allowed and max(moves) < LINED_UP_PX
    out["register"] = not out["lined_up"] and not out["mirrored"]
    what = "These subs are not lined up with the master" if master is not None else "These subs are not lined up"
    if master is None and moves and np.sort(moves)[len(moves) // 2] < LINED_UP_PX and (max(moves) >= LINED_UP_PX or unmatched > allowed):
        what = "Some of these subs are not lined up"
    to = " to it" if master is not None else ""
    if out["lined_up"]:
        out["message"] = "These subs are already lined up."
    elif out["mirrored"]:
        out["message"] = f"{what}: they look mirrored or upside down. Check 'Flip frames' or the master."
    elif moves and max(moves) >= LINED_UP_PX:
        out["message"] = f"{what} (stars move {_px(max(moves))} px). The app will line them up{to}."
    else:
        out["message"] = f"{what} (the stars are in different places). The app will line them up{to}."
    return out


def file_stamp(path) -> list:
    st = Path(path).stat()
    return [st.st_size, int(st.st_mtime)]


def reusable(saved: dict | None, paths, target=None, flip: bool = False) -> bool:
    """Is a saved registration still the answer for these files and this target?"""
    try:
        return bool(saved) and saved.get("version") == VERSION and bool(saved.get("flip")) == bool(flip) \
            and saved.get("target", "") == (str(Path(target).resolve()) if target else "") \
            and (not target or saved.get("target_stamp") == file_stamp(target)) \
            and saved.get("files") == {Path(p).name: file_stamp(p) for p in paths}
    except OSError:
        return False


def compute_registration(paths, target=None, flip: bool = False, progress=None, cancel=None) -> dict:
    """Work out one transform per sub.  `target`: a master to line the subs up to (output has its
    size); else the middle sub of the largest group that matches.  Returns
    {version, flip, target, shape [H, W], reference, files, records {name: {ok, transform, stars,
    error, movement, overlap} or {ok: False, reason}}}."""
    from scan import order_files
    paths = [Path(p) for p in paths]
    progress = progress or (lambda f, m: None)

    def stop():
        if cancel is not None and cancel.is_set():
            raise InterruptedError("cancelled")

    order = order_files(paths)
    n = len(order)
    stars, shapes, reasons = {}, {}, {}

    def take(p, s, shp):
        stars[p], shapes[p] = s, shp[-2:]
        if len(s) < MIN_PAIRS:
            reasons[p] = "too few stars in this sub (cloud?)"

    def one(p):
        stop()
        try:
            f = _stars_file(p, flip)        # before reading: a file changed meanwhile is found again next time
        except OSError:
            f = None
        s, shp = _stars_of(p, flip, NSTARS)
        if f is not None:
            _save_stars(f, s, shp[-2:])
        return s, shp

    for p in order:          # found by an earlier run (stopped, or a try with a part of the set)
        try:
            got = _load_stars(_stars_file(p, flip))
        except OSError:
            got = None
        if got:
            take(p, *got)
    todo = [p for p in order if p not in stars]
    had = n - len(todo)
    if had and todo:
        first = order.index(todo[0])
        estimate.carry(f"Carrying on from sub {had + 1} of {n}" if had - first <= THREADS
                       else f"The stars of {had} of the {n} subs were found before")
    if todo:
        estimate.tick("stars", 0, len(todo))
    with cf.ThreadPoolExecutor(THREADS) as ex:
        futs = {ex.submit(one, p): p for p in todo}
        for k, fu in enumerate(cf.as_completed(futs), 1):
            p = futs[fu]
            try:
                take(p, *fu.result())
            except InterruptedError:
                raise
            except Exception as e:  # noqa: BLE001
                reasons[p] = f"cannot be read: {type(e).__name__}: {e}"
            progress(0.85 * (had + k) / n, f"Lining up: finding stars {had + k}/{n}")
            estimate.tick("stars", k, len(todo))
    stop()
    estimate.tick("match", 0, n)
    progress(0.86, "Lining up: matching the stars")
    good = [p for p in order if p not in reasons]
    ref_name = None
    if target is not None:
        A, tshape = _stars_of(target, flip, NSTARS)
        hw = tshape[-2:]
        if len(A) < MIN_PAIRS:
            raise ValueError("Too few stars in the master to line the subs up to it")
        sols = _chain(stars, shapes, order, A, hw, n // 2, cancel)
    else:
        if not good:
            raise ValueError("No sub has enough stars to line the set up")
        sols, ref, todo = {}, None, list(good)
        for _ in range(4):        # the camera may have been re-aimed: keep the largest group
            cand = todo[len(todo) // 2]
            hw_c = shapes[cand]
            s = _chain(stars, shapes, order, stars[cand], hw_c, order.index(cand), cancel)
            s[cand] = {"transform": {"identity": True}, "stars": int(len(stars[cand])), "error": 0.0,
                       "movement": 0.0, "overlap": 1.0}
            if sum(v is not None for v in s.values()) > sum(v is not None for v in sols.values()):
                sols, ref = s, cand
            todo = [p for p in todo if p != cand and s.get(p) is None and sols.get(p) is None]
            if len(todo) <= sum(v is not None for v in sols.values()):
                break
        hw = shapes[ref]
        ref_name = ref.name
    records = {}
    for p in order:
        r = sols.get(p)
        if r is None:
            why = reasons.get(p, "its stars could not be matched with the other subs (the camera may have been re-aimed, or cloud)")
            records[p.name] = {"ok": False, "reason": why}
        elif r["overlap"] < MIN_OVERLAP:
            records[p.name] = {"ok": False, "reason": f"overlaps too little with the other subs ({r['overlap'] * 100:.0f}% of the frame)"}
        else:
            records[p.name] = {"ok": True, **r}
    progress(1.0, "Lined up")
    out = {"version": VERSION, "flip": bool(flip), "shape": [int(hw[0]), int(hw[1])], "reference": ref_name,
           "target": str(Path(target).resolve()) if target else "", "records": records,
           "files": {p.name: file_stamp(p) for p in paths}}
    if target:
        out["target_stamp"] = file_stamp(target)
    return out


def save(session_dir, reg: dict):
    d = Path(session_dir)
    d.mkdir(parents=True, exist_ok=True)
    tmp = d / (FILE_NAME + ".tmp")
    tmp.write_text(json.dumps(reg), "utf-8")
    tmp.replace(d / FILE_NAME)


def load(session_dir) -> dict | None:
    try:
        d = json.loads((Path(session_dir) / FILE_NAME).read_text("utf-8"))
        return d if isinstance(d, dict) and d.get("version") == VERSION else None
    except (OSError, ValueError):
        return None


# ======================================================================================
# resampling
# ======================================================================================
def _coords(t: dict, y0: int, y1: int, W: int, grid: tuple):
    """Sub coordinates (x, y) float32 of output rows y0:y1, linear between the grid points."""
    gx, gy = grid
    fy = np.arange(y0, y1) / GRID
    iy = fy.astype(int)
    fy = (fy - iy)[:, None]
    fx = np.arange(W) / GRID
    ix = fx.astype(int)
    fx = (fx - ix).astype(np.float32)
    out = []
    for g in (gx, gy):
        rows = (g[iy] * (1 - fy) + g[iy + 1] * fy).astype(np.float32)
        a = rows[:, ix]
        out.append(a + (rows[:, ix + 1] - a) * fx)
    return out


def _grid_values(t: dict, hw) -> tuple:
    H, W = hw
    xs = np.arange((W - 1) // GRID + 2) * GRID
    ys = np.arange((H - 1) // GRID + 2) * GRID
    X, Y = np.meshgrid(xs, ys)
    P = apply_transform(t, np.stack([X.ravel(), Y.ravel()], 1))
    return P[:, 0].reshape(X.shape), P[:, 1].reshape(X.shape)


def _cubic_weights(f: np.ndarray):
    """Catmull-Rom weights for the samples at -1, 0, 1, 2."""
    f2 = f * f
    f3 = f2 * f
    w0 = -0.5 * f3 + f2 - 0.5 * f
    w1 = 1.5 * f3 - 2.5 * f2 + 1.0
    w3 = 0.5 * f3 - 0.5 * f2
    return w0, w1, 1.0 - w0 - w1 - w3, w3


# (plain indexing, s[base], is several times faster here than s.take(base))
def _sample(data: np.ndarray, x: np.ndarray, y: np.ndarray, out: np.ndarray, kernel: str):
    """Resample into out (C, h, w) at (x, y); 0 where there is no source. `data` is the source (C, H, W),
    or a band of its rows, padded by 2 px on every side (edge values), so no index needs clipping."""
    C, Hp, Wp = data.shape
    H, W = Hp - 4, Wp - 4
    valid = (x >= 0) & (x <= W - 1) & (y >= 0) & (y <= H - 1)
    if not valid.any():
        out[:] = 0
        return
    x = np.clip(x, 0, W - 1)
    y = np.clip(y, 0, H - 1)
    ix, iy = x.astype(np.int32), y.astype(np.int32)
    fx = x - ix.astype(np.float32)
    fy = y - iy.astype(np.float32)
    # flat index of the sample at (-1, -1) from each point
    base = (iy.astype(np.intp) + 1) * Wp + (ix.astype(np.intp) + 1)
    if kernel == "linear":
        for c in range(C):
            s = data[c].reshape(-1)
            a, b = s[Wp + 1:][base], s[Wp + 2:][base]
            a += (b - a) * fx
            b, d = s[2 * Wp + 1:][base], s[2 * Wp + 2:][base]
            b += (d - b) * fx
            a += (b - a) * fy
            a[~valid] = 0
            out[c] = a
        return
    wx, wy = _cubic_weights(fx), _cubic_weights(fy)
    for c in range(C):
        s = data[c].reshape(-1)
        acc = lo = hi = None
        for j in range(4):
            line = None
            for i in range(4):
                v = s[j * Wp + i:][base]
                if i in (1, 2) and j in (1, 2):          # the four samples around the point
                    if lo is None:
                        lo, hi = v.copy(), v.copy()
                    else:
                        np.minimum(lo, v, out=lo)
                        np.maximum(hi, v, out=hi)
                v *= wx[i]
                if line is None:
                    line = v
                else:
                    line += v
            line *= wy[j]
            if acc is None:
                acc = line
            else:
                acc += line
        np.minimum(acc, hi, out=acc)                      # clamp: no rings round bright stars or hot pixels
        np.maximum(acc, lo, out=acc)
        acc[~valid] = 0
        out[c] = acc


def warp(data: np.ndarray, transform: dict, out_hw, kernel: str = "cubic", threads: int | None = None) -> np.ndarray:
    """Sub (C, H, W) float32 -> reference geometry (C, *out_hw). Strip by strip: only the source rows a
    strip needs are copied."""
    data = np.asarray(data, dtype=np.float32)
    H, W = int(out_hw[0]), int(out_hw[1])
    if transform.get("identity") and data.shape[1:] == (H, W):
        return data
    grid = _grid_values(transform, (H, W))
    out = np.empty((data.shape[0], H, W), np.float32)
    Hs = data.shape[1]

    def strip(y0):
        y1 = min(y0 + STRIP, H)
        x, y = _coords(transform, y0, y1, W, grid)
        top = int(np.clip(np.floor(y.min()) - 1, 0, Hs - 1))
        bottom = int(np.clip(np.floor(y.max()) + 4, top + 1, Hs))
        band = np.pad(data[:, top:bottom], ((0, 0), (2, 2), (2, 2)), mode="edge")
        _sample(band, x, y - np.float32(top), out[:, y0:y1], kernel)

    threads = THREADS if threads is None else threads
    if threads > 1:
        with cf.ThreadPoolExecutor(threads) as ex:
            list(ex.map(strip, range(0, H, STRIP)))
    else:
        for y0 in range(0, H, STRIP):
            strip(y0)
    return out


_WARP_LOCK = threading.Lock()


def apply_to_doc(doc, entry: dict):
    """Replace the first image of an opened document with its lined-up version (read when used)."""
    from xisf import XISFImage
    src = doc.images[0]
    H, W = entry["shape"]
    t = entry["transform"]
    path, flip = doc.path, bool(entry.get("flip"))
    mem = None if src._data is None else src.normalized()      # FITS / TIFF pixels are already in memory

    def load():                      # no reference back to the document: it must be free to go
        with _WARP_LOCK:             # one warp at a time: each needs the whole sub twice
            return warp(mem if mem is not None else read_pixels(path, flip, registered=False), t, (H, W))

    img = XISFImage(id=src.id, element=src.element, geometry=(W, H, src.channels), sample_format="Float32",
                    color_space=src.color_space, image_type=src.image_type, bounds=(0.0, 1.0),
                    _loader=load, _path=None)
    img.keywords = src.keywords
    img.properties = src.properties
    doc.images[0] = img
    return doc
