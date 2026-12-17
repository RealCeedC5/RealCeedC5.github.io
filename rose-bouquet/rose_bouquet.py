#!/usr/bin/env python3
"""
rose_bouquet.py - a procedural point-cloud sculpture of a wrapped rose bouquet.

Every petal, rosebud, leaflet, fold of wrapping paper and loop of ribbon is a
parametric sheet sampled into oriented, coloured points (no textures, no
images).  A small splatting renderer then lights the cloud with shadow maps,
multi-view ambient occlusion and petal translucency, and draws it either as a
smooth image or as a coloured glyph mosaic in the style of the reference.

    python rose_bouquet.py                  # stills: mosaic + smooth render
    python rose_bouquet.py --video          # reveal animation (needs ffmpeg)
    python rose_bouquet.py --terminal       # animate in a truecolor terminal
    python rose_bouquet.py --help           # all options

Requires numpy and Pillow.  A C compiler (gcc/clang/cc) is optional: when one
is present the rasteriser hot loop is compiled once and cached, otherwise a
pure-numpy fallback is used.
"""
from __future__ import annotations

import argparse
import ctypes
import hashlib
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time

import numpy as np

TAU = 2.0 * math.pi
GOLDEN = math.pi * (3.0 - math.sqrt(5.0))          # 137.5 deg phyllotaxis
UP = np.array([0.0, 0.0, 1.0])
FRONT = np.array([0.0, -1.0, 0.0])                  # toward the viewer
VIEW_DIR = FRONT * 0.91 + UP * 0.41                 # from the bouquet toward the camera

# ----------------------------------------------------------------------------
#  scene layout (world units, z up; the ribbon sits at z = 0)
# ----------------------------------------------------------------------------
DOME_CENTER = np.array([0.0, 0.0, 3.12])
DOME_RADIUS = 1.58
NECK_RADIUS = 0.34

# ----------------------------------------------------------------------------
#  materials
# ----------------------------------------------------------------------------
PETAL_M, LEAF_M, STEM_M, PAPER_M, RIBBON_M, WING_M, BODY_M = range(7)
#                       wrap  spec  shine sheen trans
MATERIALS = np.array([[0.42, 0.05, 12.0, 0.32, 0.70],    # petal: velvet, translucent
                      [0.10, 0.32, 60.0, 0.03, 0.28],    # leaf: waxy
                      [0.15, 0.14, 26.0, 0.00, 0.12],    # stem / sepal
                      [0.30, 0.04, 10.0, 0.10, 0.25],    # paper: matte
                      [0.08, 0.60, 34.0, 0.22, 0.10],    # ribbon: satin
                      [0.10, 0.10, 30.0, 0.10, 0.08],    # butterfly wing
                      [0.10, 0.20, 18.0, 0.00, 0.00]],   # butterfly body
                     dtype=np.float32)
# how much ambient light survives full occlusion (inter-reflection in pale materials)
AMBIENT_FLOOR = np.array([0.08, 0.05, 0.05, 0.42, 0.40, 0.3, 0.1], np.float32)


def lin(rgb):
    """sRGB 0-255 -> linear float32."""
    c = np.asarray(rgb, dtype=np.float32) / 255.0
    return np.where(c <= 0.04045, c / 12.92, ((c + 0.055) / 1.055) ** 2.4).astype(np.float32)


# Rose colourways.  heart: deep centre, dark/light: petal body from base to
# rim, edge: the rim itself, back: the outer (abaxial) face of the petal.
ROSE_PALETTES = {
    "crimson": dict(heart=(52, 0, 10), dark=(84, 2, 16), light=(150, 8, 28),
                    edge=(60, 0, 12), back=(140, 26, 44)),
    "cherry":  dict(heart=(80, 0, 16), dark=(128, 6, 28), light=(200, 20, 48),
                    edge=(108, 4, 24), back=(190, 52, 74)),
    "soft":    dict(heart=(172, 48, 94), dark=(204, 82, 126), light=(240, 146, 176),
                    edge=(246, 180, 200), back=(238, 172, 194)),
    "blush":   dict(heart=(204, 106, 126), dark=(226, 140, 156), light=(246, 188, 196),
                    edge=(250, 212, 214), back=(246, 206, 210)),
    "dusty":   dict(heart=(116, 50, 70), dark=(154, 78, 98), light=(206, 132, 146),
                    edge=(222, 166, 174), back=(214, 158, 168)),
}
# white roses: never paper-white - a cool snow, a warm ivory, a creamy heart, a faint pearl blush,
# and a pale green-white like a fresh garden rose; centres stay warmer and deeper
ROSE_PALETTES.update({
    "snow":  dict(heart=(196, 196, 180), dark=(214, 214, 206), light=(240, 240, 236),
                  edge=(248, 248, 246), back=(230, 232, 230)),
    "ivory": dict(heart=(204, 188, 150), dark=(222, 212, 188), light=(244, 238, 222),
                  edge=(250, 246, 236), back=(236, 230, 216)),
    "cream": dict(heart=(206, 182, 136), dark=(226, 208, 172), light=(246, 234, 206),
                  edge=(250, 242, 224), back=(238, 228, 206)),
    "pearl": dict(heart=(212, 176, 172), dark=(228, 208, 204), light=(246, 236, 234),
                  edge=(252, 246, 244), back=(240, 230, 228)),
    "jade":  dict(heart=(176, 190, 150), dark=(208, 216, 192), light=(238, 242, 230),
                  edge=(246, 248, 242), back=(228, 234, 222)),
})
ROSE_PALETTES.update({
    "scarlet": dict(heart=(86, 0, 8), dark=(140, 6, 16), light=(214, 26, 34),
                    edge=(118, 4, 12), back=(200, 60, 64)),
    "ruby":    dict(heart=(64, 0, 14), dark=(104, 2, 24), light=(176, 10, 42),
                    edge=(82, 0, 18), back=(166, 36, 58)),
    "wine":    dict(heart=(40, 0, 8), dark=(66, 0, 14), light=(122, 6, 28),
                    edge=(50, 0, 10), back=(120, 24, 40)),
})
FLOWER_SETS = {   # colourway -> (bloom weights, bud palettes)
    "red":   ({"crimson": 0.28, "cherry": 0.24, "scarlet": 0.2, "ruby": 0.18, "wine": 0.10},
              ["crimson", "scarlet", "ruby", "cherry", "wine", "crimson", "scarlet", "ruby"]),
    "white": ({"snow": 0.28, "ivory": 0.26, "cream": 0.16, "pearl": 0.18, "jade": 0.12},
              ["ivory", "snow", "cream", "pearl", "snow", "jade", "ivory", "pearl"]),
    "mixed": ({"crimson": 0.22, "cherry": 0.20, "soft": 0.22, "blush": 0.18, "dusty": 0.18},
              ["crimson", "cherry", "soft", "dusty", "crimson", "soft", "cherry", "blush"]),
}

# ============================================================================
#  small helpers
# ============================================================================


def smoothstep(a, b, x):
    t = np.clip((x - a) / (b - a), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def mix(a, b, t):
    return a + (b - a) * t


def normalize(v):
    v = np.asarray(v, dtype=np.float64)
    return v / np.maximum(np.linalg.norm(v, axis=-1, keepdims=True), 1e-12)


def tri(x):
    """Triangle wave: 0 at integers, 1 at half integers."""
    return 2.0 * np.abs(x - np.floor(x + 0.5))


def hash01(n, seed=0):
    """Cheap deterministic per-index noise in [0, 1)."""
    x = (np.arange(n, dtype=np.uint64) * np.uint64(2654435761) + np.uint64(seed * 97 + 1)) \
        & np.uint64(0xFFFFFFFF)
    x ^= x >> np.uint64(15)
    x = (x * np.uint64(2246822519)) & np.uint64(0xFFFFFFFF)
    x ^= x >> np.uint64(13)
    return (x & np.uint64(0xFFFFFF)).astype(np.float32) / float(0x1000000)


def flower_frame(axis, spin):
    """Rows: (u, v, axis) - an orthonormal frame spun about the flower axis."""
    a = normalize(axis)
    ref = UP if abs(a[2]) < 0.95 else np.array([1.0, 0.0, 0.0])
    e1 = normalize(np.cross(ref, a))
    e2 = np.cross(a, e1)
    c, s = math.cos(spin), math.sin(spin)
    return np.stack([c * e1 + s * e2, -s * e1 + c * e2, a])


def sheet_normals(grid, flip=False):
    du = np.gradient(grid, axis=0)
    dv = np.gradient(grid, axis=1)
    n = np.cross(du, dv)
    if flip:
        n = -n
    bad = np.linalg.norm(n, axis=-1) < 1e-14
    n = normalize(n)
    if bad.any():                      # collapsed rows (a petal tip): borrow from neighbours
        n[bad] = np.array([0.0, 0.0, 1.0])
    return n


def unit_sphere(nth, nph):
    th = np.linspace(0, math.pi, nth)[:, None]
    ph = np.linspace(0, TAU, nph)[None, :]
    return np.stack(np.broadcast_arrays(np.sin(th) * np.cos(ph), np.sin(th) * np.sin(ph),
                                        np.cos(th)), -1)


def sheet_sizes(grid):
    du = np.linalg.norm(np.gradient(grid, axis=0), axis=-1)
    dv = np.linalg.norm(np.gradient(grid, axis=1), axis=-1)
    return np.maximum(du, dv)


def value_noise(x, y, seed=0):
    """Smooth 2D value noise (vectorised) in [-1, 1]."""
    rs = np.random.RandomState(seed)
    table = rs.uniform(-1, 1, (64, 64))
    xi, yi = np.floor(x).astype(int), np.floor(y).astype(int)
    fx, fy = x - xi, y - yi
    fx, fy = fx * fx * (3 - 2 * fx), fy * fy * (3 - 2 * fy)
    a = table[xi % 64, yi % 64]
    b = table[(xi + 1) % 64, yi % 64]
    c = table[xi % 64, (yi + 1) % 64]
    d = table[(xi + 1) % 64, (yi + 1) % 64]
    return mix(mix(a, b, fx), mix(c, d, fx), fy)


# ============================================================================
#  point cloud
# ============================================================================


class Points:
    """Accumulates oriented, coloured surface samples.

    pos/nrm   : position and the sheet normal (it points to the "out" face)
    cout/cin  : linear albedo seen on the out face / the other face
    mat       : material id, order: reveal time in [0, 1]
    size      : local sample spacing (world units) -> splat footprint
    cav       : baked cavity term (crevices, petal bases)
    """

    FIELDS = ("pos", "nrm", "cout", "cin", "mat", "order", "size", "cav")

    def __init__(self):
        self.parts = {k: [] for k in self.FIELDS}

    def add(self, grid, nrm, cout, cin, mat, order, size=None, cav=1.0, mask=None):
        shp = grid.shape[:-1]

        def f3(x):
            return np.broadcast_to(np.asarray(x, np.float32), shp + (3,)).reshape(-1, 3)

        def f1(x):
            return np.broadcast_to(np.asarray(x, np.float32), shp).reshape(-1)

        if size is None:
            size = sheet_sizes(grid)
        data = dict(pos=f3(grid), nrm=f3(nrm), cout=f3(cout), cin=f3(cin),
                    mat=np.full(int(np.prod(shp)), mat, np.uint8), order=f1(order),
                    size=f1(size), cav=f1(cav))
        if mask is not None:
            keep = np.broadcast_to(mask, shp).reshape(-1)
            data = {k: v[keep] for k, v in data.items()}
        for k in self.FIELDS:
            self.parts[k].append(np.ascontiguousarray(data[k]))

    def __len__(self):
        return sum(len(p) for p in self.parts["mat"])

    def finish(self):
        cloud = Cloud()
        for k in self.FIELDS:
            arr = np.concatenate(self.parts[k]) if self.parts[k] else np.zeros(0)
            setattr(cloud, k, arr.astype(np.uint8 if k == "mat" else np.float32))
        return cloud


class Cloud:
    def subset(self, sel):
        c = Cloud()
        for k in Points.FIELDS:
            setattr(c, k, getattr(self, k)[sel])
        return c

    def __len__(self):
        return len(self.mat)


# ============================================================================
#  rasteriser kernels (C, compiled on first use; numpy fallback)
# ============================================================================

C_SOURCE = r"""
#include <math.h>
#include <stdint.h>

/* depth-tested splatting: square footprints, round for 3px and up */
void splat(int n, const float *sx, const float *sy, const float *z, const float *side,
           int W, int H, float *zbuf, int32_t *ibuf, int kmax)
{
    for (int i = 0; i < n; i++) {
        float d = z[i];
        if (!(d > 0.f)) continue;
        int k = (int)ceilf(side[i]);
        if (k < 1) k = 1;
        if (k > kmax) k = kmax;
        float cx = sx[i], cy = sy[i];
        int x0 = (int)floorf(cx - 0.5f * k + 0.5f);
        int y0 = (int)floorf(cy - 0.5f * k + 0.5f);
        if (x0 >= W || y0 >= H || x0 + k <= 0 || y0 + k <= 0) continue;
        float rr = 0.25f * (float)(k * k) * 1.2f;
        for (int yy = y0; yy < y0 + k; yy++) {
            if (yy < 0 || yy >= H) continue;
            float dy = (float)yy + 0.5f - cy;
            for (int xx = x0; xx < x0 + k; xx++) {
                if (xx < 0 || xx >= W) continue;
                if (k >= 3) {
                    float dx = (float)xx + 0.5f - cx;
                    if (dx * dx + dy * dy > rr) continue;
                }
                int p = yy * W + xx;
                if (d < zbuf[p]) { zbuf[p] = d; ibuf[p] = i; }
            }
        }
    }
}

/* percentage-closer lookup into a depth map */
void shadow_lookup(int n, const float *sx, const float *sy, const float *z,
                   int W, int H, const float *zbuf, float bias, int rad, float *out)
{
    for (int i = 0; i < n; i++) {
        int cx = (int)floorf(sx[i]), cy = (int)floorf(sy[i]);
        int lit = 0, tot = 0;
        for (int dy = -rad; dy <= rad; dy++) {
            int yy = cy + dy;
            for (int dx = -rad; dx <= rad; dx++) {
                int xx = cx + dx;
                tot++;
                if (xx < 0 || yy < 0 || xx >= W || yy >= H) { lit++; continue; }
                if (z[i] <= zbuf[yy * W + xx] + bias) lit++;
            }
        }
        out[i] = (float)lit / (float)tot;
    }
}
"""


class Kernels:
    def __init__(self):
        self.lib = None
        cc = next((c for c in ("gcc", "clang", "cc") if shutil.which(c)), None)
        if cc is None or os.environ.get("ROSE_NO_C"):
            return
        tag = hashlib.sha1(C_SOURCE.encode()).hexdigest()[:10]
        cache = os.path.join(tempfile.gettempdir(), "rose_bouquet_kernels")
        os.makedirs(cache, exist_ok=True)
        ext = ".dll" if sys.platform == "win32" else ".so"
        so = os.path.join(cache, f"kern_{tag}{ext}")
        if not os.path.exists(so):
            src = os.path.join(cache, f"kern_{tag}.c")
            with open(src, "w") as fh:
                fh.write(C_SOURCE)
            cmd = [cc, "-O3", "-ffast-math", "-shared", "-fPIC", src, "-o", so]
            if sys.platform != "win32":
                cmd.insert(2, "-march=native")
            try:
                subprocess.run(cmd, check=True, capture_output=True)
            except Exception:
                return
        try:
            lib = ctypes.CDLL(so)
        except OSError:
            return
        fp = ctypes.POINTER(ctypes.c_float)
        ip = ctypes.POINTER(ctypes.c_int32)
        lib.splat.argtypes = [ctypes.c_int, fp, fp, fp, fp, ctypes.c_int, ctypes.c_int, fp, ip, ctypes.c_int]
        lib.shadow_lookup.argtypes = [ctypes.c_int, fp, fp, fp, ctypes.c_int, ctypes.c_int, fp,
                                      ctypes.c_float, ctypes.c_int, fp]
        self.lib = lib

    @staticmethod
    def _f(a):
        return a.ctypes.data_as(ctypes.POINTER(ctypes.c_float))

    def splat(self, sx, sy, z, side, W, H, kmax=12):
        sx, sy, z, side = (np.ascontiguousarray(a, np.float32) for a in (sx, sy, z, side))
        zbuf = np.full(W * H, np.inf, np.float32)
        ibuf = np.full(W * H, -1, np.int32)
        if self.lib is not None:
            self.lib.splat(len(sx), self._f(sx), self._f(sy), self._f(z), self._f(side), W, H,
                           self._f(zbuf), ibuf.ctypes.data_as(ctypes.POINTER(ctypes.c_int32)), kmax)
            return zbuf.reshape(H, W), ibuf.reshape(H, W)
        # numpy fallback: two passes of ufunc.at over every footprint offset
        k = np.clip(np.ceil(side), 1, kmax).astype(np.int32)
        idx = np.arange(len(sx), dtype=np.int32)
        jobs = []
        for kk in np.unique(k):
            sel = np.nonzero(k == kk)[0]
            x0 = np.floor(sx[sel] - 0.5 * kk + 0.5).astype(np.int64)
            y0 = np.floor(sy[sel] - 0.5 * kk + 0.5).astype(np.int64)
            for oy in range(kk):
                for ox in range(kk):
                    if kk >= 3:
                        dx, dy = ox + 0.5 - 0.5 * kk, oy + 0.5 - 0.5 * kk
                        if dx * dx + dy * dy > 0.3 * kk * kk:
                            continue
                    xx, yy = x0 + ox, y0 + oy
                    ok = (xx >= 0) & (xx < W) & (yy >= 0) & (yy < H) & (z[sel] > 0)
                    jobs.append(((yy * W + xx)[ok], sel[ok]))
        for pix, s in jobs:
            np.minimum.at(zbuf, pix, z[s])
        for pix, s in jobs:
            hit = z[s] <= zbuf[pix]
            ibuf[pix[hit]] = idx[s[hit]]
        return zbuf.reshape(H, W), ibuf.reshape(H, W)

    def lookup(self, sx, sy, z, zbuf, bias, rad):
        H, W = zbuf.shape
        sx, sy, z = (np.ascontiguousarray(a, np.float32) for a in (sx, sy, z))
        zb = np.ascontiguousarray(zbuf.reshape(-1), np.float32)
        out = np.zeros(len(sx), np.float32)
        if self.lib is not None:
            self.lib.shadow_lookup(len(sx), self._f(sx), self._f(sy), self._f(z), W, H, self._f(zb),
                                   float(bias), int(rad), self._f(out))
            return out
        cx, cy = np.floor(sx).astype(np.int64), np.floor(sy).astype(np.int64)
        tot = 0
        for dy in range(-rad, rad + 1):
            for dx in range(-rad, rad + 1):
                xx, yy = cx + dx, cy + dy
                ok = (xx >= 0) & (yy >= 0) & (xx < W) & (yy < H)
                ref = np.full(len(sx), np.inf, np.float32)
                ref[ok] = zb[(yy * W + xx)[ok]]
                out += (z <= ref + bias)
                tot += 1
        return out / tot


KERNELS = None


def kernels():
    global KERNELS
    if KERNELS is None:
        KERNELS = Kernels()
    return KERNELS


# ============================================================================
#  ROSE
# ============================================================================


def petal_sheet(L, theta, r0, z0, a0, a1, curl, curl_from, spiral, cup, roll, phi_c,
                wave, wphase, density, round_=0.22, tip=0.0, crinkle=0.0, seed=0):
    """One petal as a (nu, nt, 3) grid in the flower's local frame.

    The petal is swept from the receptacle: u runs base -> rim along a profile
    whose angle from the flower axis is alpha(u, t) (a0 + a1 u, plus a curl
    that rolls the rim outward, strongest at the sides); t runs across the
    petal and maps to an azimuth window of +-theta around phi_c.  spiral makes
    one margin sit outside its neighbour and the other inside, which is what
    gives a rose its swirl; cup deepens the bowl and roll rolls the margins
    back into the classic pointed hybrid-tea outline.
    """
    bb = np.linspace(0.0, 1.0, 64)
    al = a0 + a1 * bb + 0.8 * curl * smoothstep(curl_from, 1.0, bb) ** 1.6
    rr = r0 + np.cumsum(np.sin(al)) * L / 63.0
    width = 2.0 * theta * (1.0 + spiral) * max(float(rr.max()), r0) + roll * L
    nu = int(np.clip(L * density * 1.1, 10, 700))
    nt = int(np.clip(width * density * 1.05, 10, 1100))

    u = np.linspace(0.0, 1.0, nu)[:, None]
    t = np.linspace(-1.0, 1.0, nt)[None, :]
    top = (1.0 - round_ * t * t - tip * np.abs(t)
           + wave * np.sin(wphase + 4.3 * t + 1.1 * np.sin(2.3 * t + 1.7 * wphase)))
    b = u * top
    tw = 0.32 + 0.68 * t * t
    alpha = a0 + a1 * b + curl * tw * smoothstep(curl_from, 1.0, b) ** 2.2
    ds = L * top / (nu - 1)
    sa, ca = np.sin(alpha), np.cos(alpha)
    zero = np.zeros((1, nt))
    rho = r0 + np.concatenate([zero, np.cumsum(0.5 * (sa[1:] + sa[:-1]), 0) * ds])
    zz = z0 + np.concatenate([zero, np.cumsum(0.5 * (ca[1:] + ca[:-1]), 0) * ds])
    h = 0.62 + 0.38 * smoothstep(0.0, 0.55, b)
    phi = phi_c + t * theta * h
    rho = rho * (1.0 + spiral * t) * (1.0 - cup * t * t * smoothstep(0.05, 0.8, b))
    rho = rho + roll * L * smoothstep(0.45, 1.0, np.abs(t)) ** 2 * smoothstep(0.3, 1.0, b)
    if crinkle:
        rho = rho + crinkle * L * b ** 2 * np.sin(23.0 * t + seed) * np.sin(9.0 * b + 1.3 * seed)
    rho = np.maximum(rho, 1e-3)
    grid = np.stack([rho * np.cos(phi), rho * np.sin(phi), zz], -1)
    return grid, np.broadcast_to(u, b.shape), np.broadcast_to(t, b.shape)


def petal_colors(u, t, k, pal, theta, rng):
    heart, dark, light = lin(pal["heart"]), lin(pal["dark"]), lin(pal["light"])
    edge, back = lin(pal["edge"]), lin(pal["back"])
    u3, t3 = u[..., None], t[..., None]
    lift = smoothstep(0.0, 0.95, u3) * (0.45 + 0.55 * k)
    body = mix(dark, light, 0.15 + 0.85 * lift)
    body = mix(heart, body, 0.35 + 0.65 * smoothstep(0.0, 0.5, k))
    rim = smoothstep(0.80, 1.0, u3) * (0.35 + 0.65 * k)
    col = mix(body, edge, 0.55 * rim)
    vein = 1.0 + 0.06 * np.sin(t3 * theta * 46.0 + 2.0 * u3) * (0.3 + 0.7 * u3)
    seed = int(rng.integers(0, 999))
    mottle = 1.0 + 0.06 * value_noise(t * 3.0 + seed, u * 2.5 + 0.5 * seed, seed=seed)[..., None]
    col = col * vein * mottle * rng.uniform(0.92, 1.07)
    col = col * (0.78 + 0.22 * smoothstep(0.0, 0.25, u3))          # deeper at the claw
    cout = mix(col, back * (0.85 + 0.15 * u3), 0.45)                 # paler reverse side
    return col.astype(np.float32), cout.astype(np.float32)


def build_rose(points, axis, light, dark, spin, spacing, origin, radius, pal, rng,
               order_base=0.0, order_span=0.1, opening=1.0, petals=30, kept=None, walls=()):
    """A fully opened hybrid-tea rose.

    Petals follow the golden-angle phyllotaxis.  The inner whorl is a tight
    cone of wide petals curving inward over the centre, the middle whorl forms
    the cupped bowl whose rims roll back into points, and the outer whorl
    spreads almost flat with strongly reflexed tips.  `light`/`dark` tint the
    petals' reverse and inner faces so neighbouring roses never look cloned.
    `walls` lists (point, normal) boundaries with blooms that sit in front.
    """
    M = flower_frame(axis, spin)
    density = 1.0 / spacing
    for i in range(petals):
        k = i / (petals - 1)
        L = radius * (0.30 + 0.72 * k ** 0.75) * rng.uniform(0.95, 1.05)
        theta = (2.25 - 1.28 * k ** 0.6) * rng.uniform(0.95, 1.05)
        r0 = radius * (0.035 + 0.10 * k)
        z0 = -radius * 0.16 * k ** 1.5
        a0 = 0.28 + 0.88 * opening * k ** 2.6 + rng.normal(0, 0.035)
        a1 = -0.78 * (1.0 - k) ** 1.2 + 0.10 * k
        curl = (0.30 + 2.10 * smoothstep(0.08, 0.7, k)) * rng.uniform(0.9, 1.1)
        curl_from = 0.74 - 0.26 * k
        spiral = 0.15 * (1.0 - k) + 0.035
        cup = 0.10 + 0.20 * k
        roll = 0.02 + 0.16 * k
        phi_c = i * GOLDEN + rng.normal(0, 0.06)
        grid, u, t = petal_sheet(L, theta, r0, z0, a0, a1, curl, curl_from, spiral, cup, roll,
                                 phi_c, wave=0.012 + 0.04 * k, wphase=rng.uniform(0, TAU),
                                 density=density, round_=0.18 + 0.06 * k, tip=0.11 * smoothstep(0.15, 0.8, k),
                                 crinkle=0.006 * k, seed=i)
        world = origin + grid @ M
        if walls:
            # where a neighbouring bloom sits in front, this rose's petals that cross the
            # shared boundary are tucked down and back beneath it, so blooms overlap the
            # way they do in a tight bouquet instead of passing through each other
            for m, nh in walls:
                over = np.maximum((world - m) @ nh + 0.03, 0.0)[..., None]
                world = world - over * 0.45 * nh - over * 1.15 * M[2]
            nrm = sheet_normals(world, flip=True)
        else:
            nrm = sheet_normals(grid, flip=True) @ M
        cin, cout = petal_colors(u, t, k, pal, theta, rng)
        cin, cout = cin * dark, cout * light
        cav = (0.40 + 0.60 * smoothstep(0.0, 0.65, u)) * (0.55 + 0.45 * smoothstep(0.0, 0.45, k))
        order = order_base + order_span * np.clip(0.06 + 0.80 * k + 0.14 * u, 0, 1)
        points.add(world, nrm, cout, cin, PETAL_M, order, sheet_sizes(world), cav)
    if kept is not None:                       # let the caller know where blooms ended up
        kept.append(np.asarray(origin))


def build_bud(points, origin, axis, spin, size, pal, rng, spacing, order0, stem_to=None):
    """A closed rosebud: tightly wrapped spiral petals, reflexing sepals, hip and stem."""
    M = flower_frame(axis, spin)
    density = 1.0 / spacing
    n = 7
    for i in range(n):
        k = i / (n - 1)
        L = size * (0.80 + 0.40 * k)
        grid, u, t = petal_sheet(L, 2.55 - 0.6 * k, size * 0.11, 0.0,
                                 0.50 + 0.10 * k, -1.20 + 0.18 * k, 0.10 + 0.55 * k ** 3, 0.72,
                                 spiral=0.16, cup=0.0, roll=0.04 * k, phi_c=i * GOLDEN + spin,
                                 wave=0.01, wphase=rng.uniform(0, TAU), density=density,
                                 round_=0.12, tip=0.10)
        cin, cout = petal_colors(u, t, 0.25 + 0.5 * k, pal, 2.0, rng)
        world = origin + grid @ M
        nrm = sheet_normals(grid, flip=True) @ M
        cav = 0.5 + 0.5 * smoothstep(0.0, 0.5, u)
        points.add(world, nrm, cout * 0.92, cin * 0.85, PETAL_M,
                   order0 + 0.02 * k + 0.02 * u, sheet_sizes(world), cav)
    # sepals: five narrow, pointed, curling away from the bud
    green_in, green_out = lin((70, 108, 58)), lin((42, 78, 40))
    for i in range(5):
        grid, u, t = petal_sheet(size * rng.uniform(0.75, 0.95), 0.42, size * 0.13, -size * 0.04,
                                 0.55, 1.10, 1.2, 0.35, spiral=0.0, cup=0.25, roll=0.0,
                                 phi_c=i * TAU / 5 + spin + 0.3, wave=0.0, wphase=0.0,
                                 density=density * 1.3, round_=0.0, tip=0.85)
        world = origin + grid @ M
        nrm = sheet_normals(grid, flip=True) @ M
        points.add(world, nrm, green_out, green_in, STEM_M, order0 - 0.01, sheet_sizes(world),
                   0.6 + 0.4 * u)
    # hip
    hip_c = origin - M[2] * size * 0.10
    sph = unit_sphere(14, 28)
    grid = hip_c + (sph * np.array([0.17, 0.17, 0.20]) * size) @ M
    points.add(grid, sph @ M, lin((58, 96, 48)), lin((58, 96, 48)), STEM_M, order0 - 0.01)
    # stem down into the bouquet
    if stem_to is not None:
        s = np.linspace(0, 1, 40)[:, None]
        a, b = hip_c - M[2] * size * 0.12, np.asarray(stem_to)
        mid = (a + b) / 2 + M[2] * 0.08
        path = (1 - s) ** 2 * a + 2 * (1 - s) * s * mid + s ** 2 * b
        add_tube(points, path, np.full(len(path), size * 0.055), lin((52, 88, 44)), STEM_M,
                 order0 - 0.02, spacing)


# ============================================================================
#  leaves, stems
# ============================================================================


def tube_grid(path, radius, nring):
    T = normalize(np.gradient(path, axis=0))
    ref = np.where(np.abs(T[:, 2:3]) < 0.9, UP, np.array([1.0, 0.0, 0.0]))
    Nn = normalize(np.cross(T, ref))
    B = np.cross(T, Nn)
    ang = np.linspace(0.0, TAU, nring)
    ring = (np.cos(ang)[None, :, None] * Nn[:, None, :] + np.sin(ang)[None, :, None] * B[:, None, :])
    grid = path[:, None, :] + np.asarray(radius)[:, None, None] * ring
    return grid, ring


def add_tube(points, path, radius, color, mat, order, spacing, cav=1.0):
    circ = TAU * float(np.max(radius))
    nring = int(np.clip(circ / spacing, 6, 64))
    grid, ring = tube_grid(path, radius, nring)
    points.add(grid, ring, color, color, mat, order, sheet_sizes(grid), cav)


def build_leaflet(points, base, d, side, n, L, W, rng, order, spacing, tone=0.0, droop=0.12):
    """Serrated, pointed rose leaflet with a folded midrib, veins and droop."""
    density = 1.0 / spacing
    nu = int(np.clip(L * density * 1.1, 12, 400))
    nq = int(np.clip(2 * W * density * 1.1, 8, 300))
    s = np.linspace(0, 1, nu)[:, None]
    q = np.linspace(-1, 1, nq)[None, :]
    saw = (s * 15.0 + 0.25 * q) % 1.0
    teeth = 1.0 + 0.085 * (saw - 0.5) * smoothstep(0.08, 0.3, s) * (1 - smoothstep(0.86, 0.98, s))
    half = W * np.sin(np.pi * np.clip(s, 0, 1) ** 0.78) ** 0.85 * teeth
    y = q * half
    x = s * L
    z = 0.30 * np.abs(y) - droop * L * s ** 2 + 0.03 * L * np.sin(3.0 * q + 5.0 * s) * s
    d, side, n = normalize(d), normalize(side), normalize(n)
    grid = base + x[..., None] * d + y[..., None] * side + z[..., None] * n
    nrm = sheet_normals(grid)
    if (nrm[nu // 2, nq // 2] @ n) < 0:
        nrm = -nrm
    top_dark, top_light = lin((22, 52, 28)), lin((44, 86, 42))
    under = lin((86, 116, 80))
    qq = np.abs(q)
    vein_mid = np.exp(-(qq / 0.05) ** 2)
    vein_sec = np.exp(-(tri(s * 7.0 - qq * 1.1) / 0.09) ** 2) * smoothstep(0.08, 0.25, qq)
    shade_ = mix(top_dark, top_light, (0.35 + 0.65 * smoothstep(1.0, 0.2, qq) * (1 - 0.4 * s))[..., None])
    cup = shade_ * (1 + 0.55 * vein_mid[..., None] + 0.22 * vein_sec[..., None])
    if tone > 0:                       # young leaves blush wine-red at the margin
        cup = mix(cup, lin((88, 28, 30)), (tone * smoothstep(0.6, 1.0, qq))[..., None])
    cup = cup * rng.uniform(0.85, 1.1)
    cdown = under * (1 + 0.3 * vein_mid[..., None])
    points.add(grid, nrm, cup, cdown, LEAF_M, order, sheet_sizes(grid), 0.65 + 0.35 * s)


def build_leaf_spray(points, base, direction, up, length, rng, order, spacing, tone=0.0):
    """Compound rose leaf: a terminal leaflet and one or two lateral pairs."""
    d = normalize(direction)
    side = normalize(np.cross(up, d))
    n = normalize(np.cross(d, side))
    rach_end = base + d * length * 0.62
    s = np.linspace(0, 1, 24)[:, None]
    path = base + s * (rach_end - base) - n * 0.03 * length * np.sin(np.pi * s)
    add_tube(points, path, np.full(len(path), 0.012), lin((50, 78, 40)), STEM_M, order, spacing)
    build_leaflet(points, rach_end, d - n * 0.15, side, n, length * 0.55, length * 0.21, rng,
                  order, spacing, tone)
    pairs = 2 if length > 0.6 else 1
    for j in range(pairs):
        f = 0.55 - 0.3 * j
        p = base + (rach_end - base) * f
        sc = 0.85 - 0.18 * j
        for sgn in (-1, 1):
            dd = normalize(d * 0.75 + side * sgn * 0.85 - n * 0.1)
            ss = normalize(np.cross(n, dd))
            build_leaflet(points, p, dd, ss, n, length * 0.45 * sc, length * 0.18 * sc, rng,
                          order, spacing, tone)


# ============================================================================
#  wrapping paper, skirt, ribbon
# ============================================================================


def paper_panel(points, psi, omega, H, R_top, flare, lift, offset, spiral, tip, folds,
                fold_amp, cout, cin, rng, order_lo, order_hi, spacing, z_neck=0.06,
                front_trim=0.0):
    """One sheet of wrapping paper gathered at the neck and flaring at the rim.

    The sheet is a twisted cone panel: constant-w lines converge at the neck, so
    the triangle-wave pleats read as folds radiating from the ribbon.  A pointed
    top corner, a rolled-out rim and per-panel radial offsets (overlap like
    petals) give the layered, hand-folded look.
    """
    density = 1.0 / spacing
    nv = int(np.clip((H + flare) * density * 1.1, 20, 1600))
    nw = int(np.clip(2 * omega * (R_top + flare) * density, 20, 2200))
    v = np.linspace(0, 1, nv)[:, None]
    w = np.linspace(-1, 1, nw)[None, :]
    ph = rng.uniform(0, TAU)
    ang = psi + omega * w
    # the paper is cut lower at the front so the blooms spill over it
    trim = 1.0 - front_trim * np.clip(np.cos(ang + math.pi / 2), 0.0, 1.0) ** 2
    top = (1.0 + tip * (1 - np.abs(w)) ** 1.6 - 0.03 * w * w + 0.012 * np.sin(7 * w + ph)) * trim
    vv = v * top
    r = NECK_RADIUS + (R_top - NECK_RADIUS) * vv ** 1.5
    z = z_neck + H * vv
    fl = smoothstep(0.62, 1.05, v * top / trim) ** 2
    r = r + flare * fl
    z = z - lift * fl
    pleat = (0.65 * (tri(folds * (w * 0.5 + 0.5) + 0.13 * math.sin(ph)) - 0.5)
             + 0.35 * np.sin(folds * 1.7 * w * math.pi + ph) * 0.5)
    pleat = fold_amp * pleat * smoothstep(0.02, 0.55, vv) * (0.25 + r)
    gather = 0.05 * np.sin(w * omega * 26.0 + 2.0 * np.sin(5.0 * w + ph)) * (1 - vv) ** 3
    r = r * (1.0 + offset + spiral * w) + pleat + gather
    grid = np.stack([r * np.cos(ang), r * np.sin(ang), z], -1)
    nrm = sheet_normals(grid, flip=True)          # out face = away from the axis
    noise = 1.0 + 0.035 * value_noise(w * 9 + 3 * psi, v * 14, seed=int(ph * 100) % 999)
    grain = 1.0 + 0.008 * value_noise(w * 140 + 7 * psi, v * 30, seed=5)   # paper fibre
    edge = 1.0 - 0.10 * smoothstep(0.975, 1.0, v)
    sh = (noise * grain * edge * (0.82 + 0.18 * smoothstep(0.0, 0.6, vv)))[..., None]
    order = mix(order_lo, order_hi, vv) + 0.02 * np.sin(w * 13 + ph)
    cav = 0.55 + 0.45 * smoothstep(0.0, 0.5, vv)
    points.add(grid, nrm, np.asarray(cout) * sh, np.asarray(cin) * sh, PAPER_M, order,
               sheet_sizes(grid), cav)


PAPER_STYLES = {
    # layer (outer face, inner face) colours from the back layer to the front one, skirt, ribbon
    "pink":  dict(layers=[((232, 184, 188), (238, 202, 202)), ((220, 156, 166), (232, 188, 190)),
                          ((202, 130, 144), (222, 168, 174))],
                  skirt=[((226, 160, 170), (240, 200, 204)), ((206, 136, 150), (232, 184, 190))],
                  ribbon=((246, 232, 224), (226, 206, 200))),
    "white": dict(layers=[((234, 231, 226), (242, 240, 236)), ((224, 221, 216), (236, 233, 229)),
                          ((212, 209, 204), (230, 227, 222))],
                  skirt=[((228, 225, 220), (240, 238, 234)), ((212, 209, 204), (232, 229, 224))],
                  ribbon=((168, 14, 36), (120, 8, 26))),
    "ivory": dict(layers=[((238, 232, 222), (244, 240, 232)), ((226, 216, 200), (238, 230, 218)),
                          ((212, 198, 178), (230, 220, 204))],
                  skirt=[((232, 222, 206), (242, 236, 226)), ((216, 202, 182), (234, 224, 208))],
                  ribbon=((222, 176, 178), (204, 156, 160))),
}


def build_wrapping(points, rng, spacing, order_lo=0.0, order_hi=0.32, paper="pink"):
    """Three nested layers of wrapping paper plus the gathered skirt below the tie."""
    style = PAPER_STYLES[paper]
    front = -math.pi / 2
    layers = [
        # panels, start, H,    R_top, flare, lift, off,  tip,  folds, amp,  trim
        (6, front + 0.30, 3.95, 1.90, 0.20, 0.03, 0.000, 0.13, 3.0, 0.060, 0.20),
        (5, front + 0.95, 3.45, 1.80, 0.15, 0.02, 0.030, 0.16, 2.5, 0.070, 0.22),
        (4, front + 0.00, 2.72, 1.60, 0.10, 0.02, 0.062, 0.20, 2.0, 0.085, 0.16),
    ]
    for li, (n, start, H, R, flare, lift, off, tip, folds, amp, trim) in enumerate(layers):
        co, ci = style["layers"][li]
        omega = math.pi / n * 1.38
        for p in range(n):
            psi = start + p * TAU / n + rng.normal(0, 0.05)
            hh = H * rng.uniform(0.95, 1.04)
            tint = rng.uniform(0.95, 1.04)
            paper_panel(points, psi, omega, hh, R * rng.uniform(0.97, 1.03), flare, lift,
                        off + 0.006 * p, 0.022, tip, folds + rng.integers(0, 2), amp,
                        lin(co) * tint, lin(ci) * tint, rng,
                        order_lo + 0.02 * li, order_hi - 0.06 * (2 - li), spacing, front_trim=trim)
    # skirt: the paper's tails gathered below the ribbon and flared out
    for li, ((col, colin), rr, rot) in enumerate(zip(style["skirt"], (0.70, 0.60), (0.0, 0.25))):
        density = 1.0 / spacing
        na = int(TAU * (NECK_RADIUS + rr) * density)
        nv = int(1.2 * density)
        a = np.linspace(0, TAU, na)[None, :] + rot
        v = np.linspace(0, 1, nv)[:, None]
        hem = 1.0 + 0.06 * np.sin(5 * a + li) + 0.03 * np.sin(13 * a + 2 * li)
        vv = v * hem * (1.0 - 0.10 * li)
        r = NECK_RADIUS * 0.97 + rr * vv ** 1.4
        pleat = 0.08 * (tri(a * 16 / TAU + 0.2 * np.sin(3 * a)) - 0.5) * smoothstep(0.0, 0.5, vv) * (0.3 + r)
        r = r * (1.0 + 0.02 * li) + pleat
        z = -0.04 - 1.10 * vv + 0.10 * vv ** 2
        grid = np.stack([r * np.cos(a), r * np.sin(a), z], -1)
        nrm = sheet_normals(grid)
        sh = (1.0 + 0.03 * np.sin(a * 40 + v * 7))[..., None]
        points.add(grid, nrm, lin(col) * sh, lin(colin) * sh, PAPER_M,
                   order_lo + 0.05 * (1 - vv), sheet_sizes(grid), 0.45 + 0.55 * smoothstep(0, 0.6, vv))
    # cut stem ends peeking out below the skirt
    for j in range(13):
        ang = j * GOLDEN
        rr = 0.21 * math.sqrt((j + 0.5) / 13)
        top = np.array([rr * math.cos(ang), rr * math.sin(ang), -0.5])
        bot = top + np.array([0.08 * math.cos(ang), 0.08 * math.sin(ang), -0.78 - 0.08 * rng.random()])
        s = np.linspace(0, 1, 30)[:, None]
        add_tube(points, top + s * (bot - top), np.full(30, 0.032), lin((54, 90, 46)) * rng.uniform(0.8, 1.1),
                 STEM_M, order_lo, spacing)
        th = np.linspace(0, 1, 6)[:, None]
        ph = np.linspace(0, TAU, 20)[None, :]
        disc = bot + 0.032 * th[..., None] * np.stack([np.cos(ph), np.sin(ph), 0 * ph], -1)
        points.add(disc, np.broadcast_to(-UP, disc.shape), lin((150, 176, 120)), lin((150, 176, 120)),
                   STEM_M, order_lo)


def strip_grid(center, wdir, halfwidth, nw):
    q = np.linspace(-1, 1, nw)[None, :, None]
    return center[:, None, :] + q * np.asarray(halfwidth)[:, None, None] * wdir[:, None, :]


def build_ribbon(points, rng, spacing, order0=0.88, paper="pink"):
    """Satin ribbon: band around the neck and a bow with two loops and V-cut tails."""
    face, reverse = (lin(c) for c in PAPER_STYLES[paper]["ribbon"])
    density = 1.0 / spacing
    # band
    na = int(TAU * 0.42 * density)
    a = np.linspace(0, TAU, na)
    nh = int(0.17 * density) + 4
    h = np.linspace(-1, 1, nh)[None, :]
    r = (NECK_RADIUS + 0.045 + 0.010 * np.sin(a * 11))[:, None] + 0.012 * (1 - h * h)
    z = 0.085 * h + 0.025 * np.sin(a)[:, None]
    grid = np.stack([r * np.cos(a)[:, None], r * np.sin(a)[:, None], z + 0 * r], -1)
    points.add(grid, sheet_normals(grid, flip=True), face, reverse, RIBBON_M, order0)

    K = np.array([0.0, -(NECK_RADIUS + 0.11), 0.02])
    ex, ez, ef = np.array([1.0, 0, 0]), UP, FRONT
    for side in (-1.0, 1.0):
        # loop: a flattened ring swung out sideways, its front strand facing the viewer
        a1 = side * ex
        a2 = normalize(ef * 0.50 + ez * 0.87)      # loop plane leans back: we see into each loop
        n = int(2.6 * density)
        th = np.linspace(0, TAU, n)
        A, B = 0.50, 0.25
        x = A * (1 - np.cos(th)) / 2
        y = B * np.sin(th) * (0.25 + 0.75 * (1 - np.cos(th)) / 2)
        c = (K + x[:, None] * a1 + y[:, None] * a2
             + (0.06 * x / A - 0.02 * np.sin(th) ** 2)[:, None] * ez)
        T = normalize(np.gradient(c, axis=0))
        w0 = normalize(np.cross(a1, a2))
        w0 = normalize(w0[None, :] - T * (T @ w0)[:, None])        # keep it square to the tangent
        roll = 0.25 * side * np.sin(th)                  # a soft twist along the loop
        wdir = normalize(w0 * np.cos(roll)[:, None] + np.cross(T, w0) * np.sin(roll)[:, None])
        half = 0.080 * (1 + 0.55 * ((1 - np.cos(th)) / 2) ** 1.5)
        g = strip_grid(c, wdir, half, int(0.30 * density) + 4)
        nrm = sheet_normals(g)
        nrm = nrm * np.sign(np.einsum("ijk,k->ij", nrm, ef))[..., None]
        points.add(g, nrm, face, reverse, RIBBON_M, order0 + 0.03)
        # tail: falls from the knot with a slow twist and a V notch
        n = int(1.2 * density)
        s = np.linspace(0, 1, n)
        c = (K + (side * (0.05 + 0.24 * s + 0.06 * np.sin(s * 4.5)))[:, None] * ex
             + (-1.00 * s + 0.08 * s * s)[:, None] * ez + (0.07 * np.sin(np.pi * s) + 0.02)[:, None] * ef)
        T = normalize(np.gradient(c, axis=0))
        w0 = normalize(np.cross(ef[None, :], T))
        tw = side * (0.20 + 0.65 * np.sin(np.pi * s * 0.95))
        wdir = normalize(w0 * np.cos(tw)[:, None] + np.cross(T, w0) * np.sin(tw)[:, None])
        nw = int(0.17 * density) + 4
        g = strip_grid(c, wdir, 0.072 + 0.012 * s, nw)
        q = np.linspace(-1, 1, nw)[None, :]
        keep = s[:, None] < 1.0 - 0.09 * (1 - np.abs(q))
        nrm = sheet_normals(g)
        nrm = nrm * np.sign(np.einsum("ijk,k->ij", nrm, ef) + 1e-6)[..., None]
        points.add(g, nrm, face, reverse, RIBBON_M, order0 + 0.02, mask=keep)
    # knot: a short band wrapped round the crossing
    a = np.linspace(0, TAU, int(TAU * 0.08 * density) + 12)[None, :]
    h = np.linspace(-1, 1, int(0.16 * density) + 4)[:, None]
    rr = 0.072 * (1 + 0.10 * (1 - h * h))
    off = np.stack(np.broadcast_arrays(0.075 * h, -rr * np.cos(a), rr * np.sin(a) * 1.15), -1)
    knot = K + FRONT * 0.035 + off
    nrm = normalize(np.stack(np.broadcast_arrays(0 * h, -np.cos(a), np.sin(a)), -1))
    points.add(knot, nrm, face, reverse, RIBBON_M, order0 + 0.04)


# ============================================================================
#  butterfly
# ============================================================================


def butterfly_points(center, fwd, up_hint, flap, scale, spacing, order=0.96):
    """A blue morpho: iridescent upper wings, brown underside, body and antennae.

    fwd is the heading, up_hint the direction the back faces (tilting it toward
    the camera shows the wings' upper side), flap the wing elevation in radians.
    """
    pts = Points()
    center = np.asarray(center, np.float64)
    fwd = normalize(fwd)
    right = normalize(np.cross(fwd, up_hint))
    up = np.cross(right, fwd)
    density = 1.0 / spacing
    wings = [  # theta range, outline control points (theta, R)
        (0.18, 1.70, [(0.18, 0.55), (0.45, 0.93), (0.62, 1.03), (0.95, 0.84), (1.30, 0.70), (1.70, 0.60)]),
        (1.55, 2.95, [(1.55, 0.60), (1.95, 0.80), (2.35, 0.72), (2.70, 0.55), (2.95, 0.30)]),
    ]
    blue_hi, blue_lo, rim = lin((40, 150, 255)), lin((8, 40, 170)), lin((4, 6, 16))
    under = lin((120, 92, 62))
    for sgn in (-1.0, 1.0):
        for wi, (t0, t1, ctrl) in enumerate(wings):
            nth = int((t1 - t0) * 0.5 * scale * density) + 12
            nr = int(scale * density) + 8
            th = np.linspace(t0, t1, nth)[None, :]
            R = np.interp(th, [c[0] for c in ctrl], [c[1] for c in ctrl])
            R = R * (1 + 0.04 * np.sin(th * 18)) * scale
            rr = np.linspace(0.02, 1.0, nr)[:, None] * R
            lx = rr * np.cos(th) - 0.04 * scale
            ly = rr * np.sin(th)
            fl = flap * (0.9 if wi == 0 else 1.0)
            y = ly * math.cos(fl)
            z = ly * math.sin(fl) + 0.02 * scale * np.sin(rr / scale * 6)
            grid = (center + lx[..., None] * fwd + (sgn * y)[..., None] * right + z[..., None] * up)
            nrm = sheet_normals(grid)
            if (nrm[nr // 2, nth // 2] @ up) < 0:
                nrm = -nrm
            f = (rr / R)[..., None]
            col = mix(blue_hi, blue_lo, smoothstep(0.1, 0.85, f[..., 0])[..., None])
            border = smoothstep(0.80, 0.88, f[..., 0])[..., None]
            col = mix(col, rim, border)
            spots = (np.sin(th * 26) > 0.86) & (f[..., 0] > 0.90) & (f[..., 0] < 0.96) & (wi == 0)
            col = np.where(spots[..., None], lin((235, 240, 255)), col)
            uc = under * (0.8 + 0.3 * f)
            pts.add(grid, nrm, col * 0.9, uc, WING_M, order)
    # body + head + antennae
    s = np.linspace(-1, 1, 40)[:, None]
    body = center[None, :] + s * fwd * 0.30 * scale
    add_tube(pts, body, 0.045 * scale * np.sqrt(np.clip(1 - s[:, 0] ** 2, 0.05, 1)),
             lin((14, 13, 18)), BODY_M, order, spacing * 0.5)
    for sgn in (-1, 1):
        a = np.linspace(0, 1, 24)[:, None]
        base = center + fwd * 0.28 * scale
        path = base + a * (fwd * 0.42 * scale + right * sgn * 0.16 * scale + up * 0.12 * scale)
        add_tube(pts, path, np.full(24, 0.008 * scale + 0.0), lin((14, 13, 18)), BODY_M, order, spacing * 0.5)
    return pts


# ============================================================================
#  the bouquet
# ============================================================================


def fib_cap(n, cap, offset=0.5):
    i = np.arange(n) + offset
    polar = np.arccos(1 - (i / n) * (1 - math.cos(cap)))
    az = i * GOLDEN
    return np.stack([np.sin(polar) * np.cos(az), np.sin(polar) * np.sin(az), np.cos(polar)], -1)


def tilt_toward_viewer(d, amount=0.20):
    return normalize(d + FRONT * amount)


def spread_order(n, rng):
    """Order in which roses appear: from the crown outward with a little shuffle."""
    return np.argsort(np.arange(n) + rng.normal(0, 1.4, n))


def build_bouquet(spacing=0.006, seed=7, n_roses=21, verbose=True, flowers="white", paper="pink"):
    rng = np.random.default_rng(seed)
    pts = Points()
    t0 = time.time()

    # --- rose placement on the dome ---------------------------------------
    dirs = fib_cap(n_roses, math.radians(68))
    dirs = normalize(dirs + rng.normal(0, 0.035, dirs.shape))
    dirs = np.array([tilt_toward_viewer(d, 0.30) for d in dirs])
    radii = rng.uniform(0.43, 0.51, n_roses)
    radii[0] *= 1.06
    bloom_weights, bud_pals = FLOWER_SETS[flowers]
    names = list(bloom_weights)
    weights = np.array([bloom_weights[k] for k in names])
    assigned = []
    for i in range(n_roses):            # colour so neighbours differ
        dist = [np.arccos(np.clip(dirs[i] @ dirs[j], -1, 1)) for j in range(i)]
        near = {assigned[j] for j in np.argsort(dist)[:3]} if i else set()
        w = np.array([0.0 if nm in near else weights[k] for k, nm in enumerate(names)])
        assigned.append(names[rng.choice(len(names), p=w / w.sum())])
    appear = spread_order(n_roses, rng)
    rank = np.empty(n_roses)
    rank[appear] = np.arange(n_roses)
    kept = []
    axes = [normalize(d + UP * 0.30 + FRONT * 0.10) for d in dirs]
    heads = [DOME_CENTER + d * DOME_RADIUS + a * 0.2 * r for d, a, r in zip(dirs, axes, radii)]
    for i in range(n_roses):
        d = dirs[i]
        axis = axes[i]
        origin = DOME_CENTER + d * DOME_RADIUS
        pal = ROSE_PALETTES[assigned[i]]
        walls = []
        for j in range(n_roses):
            gap = heads[j] - heads[i]
            dist = float(np.linalg.norm(gap))
            in_front = (heads[j] - heads[i]) @ VIEW_DIR > 0.0       # j overlaps i
            if j != i and in_front and dist < 1.9 * (radii[i] + radii[j]):
                walls.append((heads[i] + gap * radii[i] / (radii[i] + radii[j]), gap / dist))
        build_rose(pts, axis, light=rng.uniform(0.96, 1.04), dark=rng.uniform(0.95, 1.05),
                   spin=rng.uniform(0, TAU), spacing=spacing, origin=origin, radius=radii[i],
                   pal=pal, rng=rng, order_base=0.30 + 0.42 * rank[i] / n_roses, order_span=0.16,
                   opening=rng.uniform(0.85, 1.08), petals=30 if radii[i] > 0.47 else 27, kept=kept,
                   walls=walls)
    if verbose:
        print(f"  roses      {len(pts):>9,d} pts  {time.time() - t0:5.1f}s", flush=True)

    # --- rosebuds in the gaps ---------------------------------------------
    cand = normalize(fib_cap(500, math.radians(66)))
    cand = np.array([tilt_toward_viewer(d, 0.30) for d in cand])
    gap = np.min(np.arccos(np.clip(cand @ dirs.T, -1, 1)), axis=1)
    buds = []
    for j in np.argsort(-gap):
        if len(buds) >= 8:
            break
        if all(np.arccos(np.clip(cand[j] @ cand[b], -1, 1)) > 0.42 for b in buds):
            buds.append(j)
    for bi, j in enumerate(buds):
        d = cand[j]
        origin = DOME_CENTER + d * (DOME_RADIUS + 0.30)
        axis = normalize(d + UP * 0.6)
        build_bud(pts, origin, axis, rng.uniform(0, TAU), rng.uniform(0.21, 0.26),
                  ROSE_PALETTES[bud_pals[bi % len(bud_pals)]], rng, spacing * 0.9,
                  0.66 + 0.02 * bi, stem_to=DOME_CENTER + d * DOME_RADIUS * 0.92)
    if verbose:
        print(f"  + buds     {len(pts):>9,d} pts  {time.time() - t0:5.1f}s", flush=True)

    # --- foliage: a dark bed under the blooms, sprays at the rim and between
    bed = fib_cap(int(2 * math.pi * DOME_RADIUS ** 2 / (spacing * 2.2) ** 2 * 0.70), math.radians(92))
    bed = np.array([tilt_toward_viewer(d, 0.25) for d in bed])
    bed_pos = DOME_CENTER + bed * DOME_RADIUS * 0.92
    nb = len(bed)
    tone = 0.55 + 0.45 * value_noise(bed[:, 0] * 6 + 9, bed[:, 1] * 6 + bed[:, 2] * 3, seed=3)
    bed_col = lin((14, 36, 18))[None, :] * tone[:, None]
    pts.add(bed_pos[:, None, :], bed[:, None, :], bed_col[:, None, :], bed_col[:, None, :], LEAF_M,
            0.24 + 0.05 * hash01(nb, 5)[:, None], np.full((nb, 1), spacing * 2.2), 0.35)
    n_rim = 17
    for j in range(n_rim):
        az = j * TAU / n_rim + rng.normal(0, 0.08)
        pol = math.radians(rng.uniform(62, 76))
        d = np.array([math.sin(pol) * math.cos(az), math.sin(pol) * math.sin(az), math.cos(pol)])
        base = DOME_CENTER + d * DOME_RADIUS * 0.92
        direction = normalize(d + UP * rng.uniform(0.45, 0.85))
        build_leaf_spray(pts, base, direction, UP, rng.uniform(0.6, 0.82), rng,
                         0.26 + 0.04 * rng.random(), spacing * 1.1, tone=0.4 if j % 5 == 0 else 0.0)
    if verbose:
        print(f"  + foliage  {len(pts):>9,d} pts  {time.time() - t0:5.1f}s", flush=True)

    # --- wrapping, skirt, ribbon ------------------------------------------
    build_wrapping(pts, rng, spacing * 2.1, paper=paper)
    build_ribbon(pts, rng, spacing * 0.9, paper=paper)
    if verbose:
        print(f"  + wrapping {len(pts):>9,d} pts  {time.time() - t0:5.1f}s", flush=True)
    return pts.finish()


# ============================================================================
#  camera, lighting bake, shading
# ============================================================================


class Camera:
    def __init__(self, eye, target, fov_deg, width, height, up=UP):
        self.eye = np.asarray(eye, np.float64)
        fwd = normalize(np.asarray(target, np.float64) - self.eye)
        right = normalize(np.cross(fwd, up))
        upv = np.cross(right, fwd)
        self.R = np.stack([right, upv, fwd]).astype(np.float32)
        self.f = 0.5 * height / math.tan(math.radians(fov_deg) / 2)
        self.W, self.H = int(width), int(height)

    def project(self, P):
        rel = (P - self.eye.astype(np.float32)) @ self.R.T
        z = rel[:, 2]
        inv = self.f / np.maximum(z, 1e-4)
        return self.W * 0.5 + rel[:, 0] * inv, self.H * 0.5 - rel[:, 1] * inv, z, inv


def orbit_camera(width, height, azimuth=0.0, elevation=24.0, distance=21.0, fov=18.5,
                 target=(0.0, 0.0, 2.22)):
    el, az = math.radians(elevation), math.radians(azimuth)
    target = np.asarray(target)
    eye = target + distance * np.array([math.sin(az) * math.cos(el), -math.cos(az) * math.cos(el),
                                        math.sin(el)])
    return Camera(eye, target, fov, width, height)


LIGHTS = [  # direction toward the light, colour*intensity, shadow-map resolution
    (normalize([-0.55, -0.95, 0.72]), np.array([1.00, 0.93, 0.86]) * 2.00, 2048),   # key
    (normalize([0.95, -0.55, 0.30]), np.array([0.85, 0.78, 0.90]) * 0.42, 1024),    # cool fill
    (normalize([0.35, 1.00, 0.55]), np.array([1.00, 0.86, 0.90]) * 1.30, 1024),     # back rim
]


def ortho_map(P, S, d, res, center, radius, footprint=1.5):
    d = normalize(d)
    ref = UP if abs(d[2]) < 0.9 else np.array([1.0, 0.0, 0.0])
    a = normalize(np.cross(ref, d))
    b = np.cross(d, a)
    basis = np.stack([a, b, d]).astype(np.float32)
    scale = res / (2.0 * radius)
    rel = (P - center.astype(np.float32)) @ basis.T
    sx = (rel[:, 0] + radius) * scale
    sy = (radius - rel[:, 1]) * scale
    depth = (radius * 2.0 - rel[:, 2]).astype(np.float32)       # small = near the light
    zbuf, _ = kernels().splat(sx, sy, depth, S * scale * footprint, res, res)
    return dict(basis=basis, scale=scale, radius=radius, center=center, zbuf=zbuf)


def map_lookup(m, P, N, d, bias_px, rad):
    n_l = N * np.sign((N @ d.astype(np.float32)))[:, None]          # side facing the light
    Q = P + n_l * (bias_px / m["scale"]) * 1.5
    rel = (Q - m["center"].astype(np.float32)) @ m["basis"].T
    sx = (rel[:, 0] + m["radius"]) * m["scale"]
    sy = (m["radius"] - rel[:, 1]) * m["scale"]
    depth = m["radius"] * 2.0 - rel[:, 2]
    return kernels().lookup(sx, sy, depth, m["zbuf"], bias_px / m["scale"], rad)


def bake_lighting(cloud, ao_dirs=18, verbose=True):
    """Per-point light visibility (soft shadow maps) and ambient occlusion."""
    t0 = time.time()
    P, N, S = cloud.pos, cloud.nrm, cloud.size
    center = ((P.max(0) + P.min(0)) / 2).astype(np.float64)
    radius = float(np.linalg.norm(P - center.astype(np.float32), axis=1).max()) * 1.01
    shadows = []
    for d, _, res in LIGHTS:
        m = ortho_map(P, S, d, res, center, radius)
        shadows.append(map_lookup(m, P, N, d, bias_px=1.6, rad=2))
    ao = np.zeros(len(P), np.float32)
    rs = np.random.RandomState(11)
    wsum = 0.0
    pole = normalize(UP + FRONT * 0.75)          # studio environment: overhead and in front
    frame = flower_frame(pole, 0.0)
    for i in range(ao_dirs):                     # cosine-weighted hemisphere around the pole
        z = math.sqrt((i + rs.uniform(0.2, 0.8)) / ao_dirs) * 0.92 + 0.08
        az = i * GOLDEN + rs.uniform(-0.2, 0.2)
        r = math.sqrt(max(0.0, 1 - z * z))
        d = normalize(np.array([r * math.cos(az), r * math.sin(az), z]) @ frame)
        m = ortho_map(P, S, d, 640, center, radius, footprint=1.7)
        w = 0.6 + 0.4 * z
        ao += w * map_lookup(m, P, N, d, bias_px=1.8, rad=1)
        wsum += w
    ao /= wsum
    if verbose:
        print(f"  lighting baked ({len(LIGHTS)} shadow maps, {ao_dirs} AO views) "
              f"{time.time() - t0:5.1f}s", flush=True)
    return dict(shadow=np.stack(shadows, 1).astype(np.float32), ao=ao)


def shade(cloud, bake, eye):
    """Linear radiance per point for a viewer at `eye`."""
    P, N = cloud.pos, cloud.nrm
    V = (eye.astype(np.float32) - P)
    V /= np.linalg.norm(V, axis=1, keepdims=True)
    ndv = np.einsum("ij,ij->i", N, V)
    front = ndv >= 0
    n = N * np.where(front, 1.0, -1.0).astype(np.float32)[:, None]
    adv = np.abs(ndv)
    alb = np.where(front[:, None], cloud.cout, cloud.cin)
    mp = MATERIALS[cloud.mat]
    wrap, ks, shine, sheen, trans = (mp[:, i] for i in range(5))
    ao = bake["ao"]
    cav = cloud.cav
    out = np.zeros_like(alb)
    for li, (d, col, _) in enumerate(LIGHTS):
        d32 = d.astype(np.float32)
        vis = bake["shadow"][:, li]
        if li > 0:
            vis = vis * (0.35 + 0.65 * np.maximum(ao, AMBIENT_FLOOR[cloud.mat]))
        ndl = n @ d32
        diff = np.clip((ndl + wrap) / (1.0 + wrap), 0.0, None)
        back = np.clip(-ndl, 0.0, None) ** 1.3 * trans
        Hh = V + d32
        Hh /= np.linalg.norm(Hh, axis=1, keepdims=True)
        ndh = np.clip(np.einsum("ij,ij->i", n, Hh), 0.0, 1.0)
        spec = ks * ndh ** shine * (0.5 + 0.5 * np.clip(ndl * 4, 0, 1))
        glow = np.power(np.maximum(alb, 1e-5), 1.35) * 2.1        # light through thin petals
        term = alb * (diff * cav ** 0.35)[:, None] + glow * back[:, None] + spec[:, None]
        out += term * (vis[:, None] * col.astype(np.float32))
    # saturated subsurface fill: shadowed petals stay deep pink/red instead of going grey
    out += np.power(np.maximum(alb, 1e-5), 1.9) * ((0.30 * trans + 0.04) * ao)[:, None]
    sky = (0.18 + 0.12 * n[:, 2])[:, None] * np.array([0.98, 0.94, 0.98], np.float32)
    bounce = (0.06 * np.clip(-n[:, 2], 0, 1))[:, None] * np.array([1.0, 0.7, 0.75], np.float32)
    floor = AMBIENT_FLOOR[cloud.mat]
    occl = floor + (1.0 - floor) * ao * ao
    out += alb * (sky + bounce) * (occl * cav)[:, None]
    sh = (sheen * (1.0 - adv) ** 3.0 * ao)[:, None]
    out += sh * (0.45 * alb + 0.10)
    return out


def _aces(x):
    return np.clip((x * (2.51 * x + 0.03)) / (x * (2.43 * x + 0.59) + 0.14), 0.0, 1.0)


def tonemap(x, exposure=1.0):
    """ACES curve, mostly applied to the peak channel so bright pinks keep their hue."""
    x = np.maximum(x * exposure, 0.0)
    peak = np.max(x, axis=-1, keepdims=True)
    hue_kept = x * (_aces(peak) / np.maximum(peak, 1e-6))
    y = 0.72 * hue_kept + 0.28 * _aces(x)
    return np.where(y <= 0.0031308, 12.92 * y, 1.055 * np.power(y, 1 / 2.4) - 0.055)


# ============================================================================
#  image passes
# ============================================================================


def box_blur(img, r):
    if r < 1:
        return img
    out = img
    for axis in (0, 1):
        pad = [(0, 0)] * out.ndim
        pad[axis] = (r + 1, r)
        c = np.cumsum(np.pad(out, pad, mode="edge"), axis=axis, dtype=np.float64)
        hi = np.take(c, np.arange(2 * r + 1, c.shape[axis]), axis=axis)
        lo = np.take(c, np.arange(0, c.shape[axis] - 2 * r - 1), axis=axis)
        out = ((hi - lo) / (2 * r + 1)).astype(np.float32)
    return out


def blur(img, r, passes=3):
    for _ in range(passes):
        img = box_blur(img, r)
    return img


def depth_relief(zbuf, mask, radius, strength):
    """Unsharp-masked depth: darkens crevices between petals, lifts petal rims."""
    z = np.where(mask, zbuf, 0.0).astype(np.float32)
    m = mask.astype(np.float32)
    zb = blur(z, radius) / np.maximum(blur(m, radius), 1e-3)
    delta = np.where(mask, z - zb, 0.0)
    dark = np.clip(delta * strength, 0.0, 0.62)
    lift = np.clip(-delta * strength * 0.35, 0.0, 0.10)
    return (1.0 - dark + lift).astype(np.float32)


def render_image(pos, size, radiance, cam, ss=1, footprint=1.3, relief=0.85, bloom=0.08,
                 exposure=0.8, mats=None):
    """Splat shaded points through `cam`.

    Returns (sRGB float HxWx3, coverage HxW), plus a material-id image (255 =
    background) when per-point `mats` are given."""
    W, H = cam.W * ss, cam.H * ss
    big = Camera.__new__(Camera)
    big.__dict__.update(cam.__dict__)
    big.W, big.H, big.f = W, H, cam.f * ss
    sx, sy, z, inv = big.project(pos)
    zbuf, ibuf = kernels().splat(sx, sy, z, size * inv * footprint, W, H)
    mask = ibuf >= 0
    img = np.zeros((H, W, 3), np.float32)
    img[mask] = radiance[ibuf[mask]]
    if relief > 0 and mask.any():
        span = float(np.median(z[z > 0])) * 0.012
        img *= depth_relief(zbuf, mask, max(2, int(3 * W / 1080)), relief / span)[..., None]
    if bloom > 0:
        q = 4
        small = img[: H // q * q, : W // q * q].reshape(H // q, q, W // q, q, 3).mean((1, 3))
        glow = blur(np.clip(small * exposure - 1.10, 0, None), max(2, int(6 * W / q / 1080)))
        glow = np.repeat(np.repeat(glow, q, 0), q, 1)
        img[: glow.shape[0], : glow.shape[1]] += bloom * glow / exposure
    rgb = tonemap(img, exposure)
    alpha = mask.astype(np.float32)
    if ss > 1:
        rgb = rgb.reshape(cam.H, ss, cam.W, ss, 3).mean((1, 3))
        alpha = alpha.reshape(cam.H, ss, cam.W, ss).mean((1, 3))
    if mats is None:
        return rgb.astype(np.float32), alpha
    matbuf = np.where(mask, np.asarray(mats, np.uint8)[np.maximum(ibuf, 0)], 255).astype(np.uint8)
    return rgb.astype(np.float32), alpha, matbuf[ss // 2::ss, ss // 2::ss][: cam.H, : cam.W]


# ----------------------------------------------------------------------------
#  glyph mosaic (the reference's terminal-art look)
# ----------------------------------------------------------------------------

GLYPHS = "@#%&$8BWMNQ0DOXZmwqpdbkhao*+=~-:."
_ATLAS = {}


def glyph_atlas(cw, ch):
    if (cw, ch) in _ATLAS:
        return _ATLAS[cw, ch]
    from PIL import Image, ImageDraw, ImageFont
    up = 4                                     # draw 4x larger, then downsample (antialiased)
    font = None
    for path in ("DejaVuSansMono-Bold.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSansMono-Bold.ttf",
                 "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", "Menlo.ttc",
                 "/System/Library/Fonts/Menlo.ttc", "consolab.ttf", "consola.ttf", "cour.ttf"):
        try:
            font = ImageFont.truetype(path, int(ch * up * 0.95))
            break
        except OSError:
            continue
    if font is None:
        font = ImageFont.load_default()
    masks = []
    for g in GLYPHS:
        im = Image.new("L", (cw * up * 2, ch * up * 2), 0)
        dr = ImageDraw.Draw(im)
        dr.text((cw * up // 2, ch * up // 2), g, fill=255, font=font)
        box = im.getbbox() or (0, 0, 1, 1)
        # stretch the inked part to ~90% of the cell so rows knit together
        bw, bh = box[2] - box[0], box[3] - box[1]
        sc = min(cw * up * 0.92 / bw, ch * up * 0.94 / bh) if g not in ".-:~" else 1.0
        glyph = im.crop(box).resize((max(1, int(bw * sc)), max(1, int(bh * sc))), Image.LANCZOS)
        cell = Image.new("L", (cw * up, ch * up), 0)
        cell.paste(glyph, ((cw * up - glyph.width) // 2, (ch * up - glyph.height) // 2))
        masks.append(np.asarray(cell.resize((cw, ch), Image.LANCZOS), np.float32) / 255.0)
    masks = np.stack(masks)
    cover = masks.mean((1, 2))
    order = np.argsort(-cover)
    _ATLAS[cw, ch] = (masks[order], cover[order])
    return _ATLAS[cw, ch]


def cell_colors(rgb, alpha, cw, ch):
    H, W = rgb.shape[:2]
    rows, cols = H // ch, W // cw
    c = rgb[: rows * ch, : cols * cw].reshape(rows, ch, cols, cw, 3)
    a = alpha[: rows * ch, : cols * cw].reshape(rows, ch, cols, cw)
    cov = a.mean((1, 3))
    col = (c * a[..., None]).sum((1, 3)) / np.maximum(a.sum((1, 3)), 1e-6)[..., None]
    return col, cov


def mosaic(rgb, alpha, cw=6, ch=10, min_cover=0.42, seed=1):
    """Re-draw the image as coloured monospace glyphs, one per cell."""
    H, W = rgb.shape[:2]
    col, cov = cell_colors(rgb, alpha, cw, ch)
    rows, cols = cov.shape
    masks, cover = glyph_atlas(cw, ch)
    lum = col @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    rnd = hash01(rows * cols, seed).reshape(rows, cols)
    ng = len(masks)
    # bright cells get dense glyphs, darker ones sparser, with a little shuffle for texture
    gi = np.clip(((1.0 - np.sqrt(np.clip(lum, 0, 1))) * 0.75 + rnd * 0.35) * (ng - 1), 0, ng - 1).astype(int)
    lo, hi = 0.70, 1.26                        # cell background / glyph stroke, mean-preserving
    tex = (lo + (hi - lo) * masks[gi]) / (lo + (hi - lo) * cover[gi])[..., None, None]
    out = col[:, :, None, None, :] * tex[..., None]
    out = np.where((cov > min_cover)[:, :, None, None, None], out, 0.0)
    out = np.clip(out, 0, 1).transpose(0, 2, 1, 3, 4).reshape(rows * ch, cols * cw, 3)
    full = np.zeros_like(rgb)
    full[: rows * ch, : cols * cw] = out
    return full


# ----------------------------------------------------------------------------
#  "ref" texture: coarse colour blocks overlaid with rows of tiny words naming the
#  material underneath ([]-rose, []-paper, ...), as in the reference image
# ----------------------------------------------------------------------------

WORDS = {PETAL_M: "[]-rose", LEAF_M: "[]-leaf", STEM_M: "[]-stem", PAPER_M: "[]-paper",
         RIBBON_M: "[]-ribbon", WING_M: "[]-wing", BODY_M: "[]-wing"}
_TEXT_ATLAS = {}


def text_atlas(tw, th):
    """Antialiased masks (n, th, tw) for every character used in WORDS."""
    if (tw, th) in _TEXT_ATLAS:
        return _TEXT_ATLAS[tw, th]
    from PIL import Image, ImageDraw, ImageFont
    chars = sorted(set("".join(WORDS.values())))
    up = 6
    font = None
    for path in ("DejaVuSansMono.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf", "Menlo.ttc",
                 "/System/Library/Fonts/Menlo.ttc", "consola.ttf", "cour.ttf"):
        try:
            font = ImageFont.truetype(path, int(th * up * 1.05))
            break
        except OSError:
            continue
    if font is None:
        font = ImageFont.load_default()
    asc = font.getbbox("hd[]")
    masks = []
    for ch in chars:
        im = Image.new("L", (tw * up, th * up), 0)
        dr = ImageDraw.Draw(im)
        box = dr.textbbox((0, 0), ch, font=font)
        x = (tw * up - (box[2] - box[0])) / 2 - box[0]
        y = (th * up - (asc[3] - asc[1])) / 2 - asc[1]
        dr.text((x, y), ch, fill=255, font=font)
        masks.append(np.asarray(im.resize((tw, th), Image.LANCZOS), np.float32) / 255.0)
    _TEXT_ATLAS[tw, th] = (chars, np.stack(masks))
    return _TEXT_ATLAS[tw, th]


def ref_sizes(width):
    """Block and text-cell sizes that keep the reference's proportions at any width."""
    block = max(4, round(width / 135))
    th = max(5, round(width / 135))
    return block, max(3, round(th * 0.62)), th


def word_cells(mat, tw, th, stagger=3):
    """Character index and coverage for each text cell, from the material image."""
    H, W = mat.shape
    tr, tc = H // th, W // tw
    cm = mat[th // 2: tr * th: th, tw // 2: tc * tw: tw][:tr, :tc]
    chars, _ = text_atlas(tw, th)
    rows, cols = np.arange(cm.shape[0])[:, None], np.arange(cm.shape[1])[None, :]
    idx = np.zeros(cm.shape, np.int32)
    has = np.zeros(cm.shape, bool)
    for m, word in WORDS.items():
        lut = np.array([chars.index(c) for c in word])
        sel = cm == m
        idx = np.where(sel, lut[(cols + rows * stagger) % len(word)], idx)
        has |= sel
    return idx, has


def ref_texture(rgb, alpha, mat, block=None, tw=None, th=None, min_cover=0.45, ink=0.5):
    """Pixel blocks of the render, written over with the material's name in small type."""
    H, W = rgb.shape[:2]
    b0, tw0, th0 = ref_sizes(W)
    block, tw, th = block or b0, tw or tw0, th or th0
    # sharpen petal edges first so the spirals survive being cut into blocks
    soft = blur(rgb * alpha[..., None], max(1, block // 2)) / np.maximum(
        blur(alpha, max(1, block // 2)), 1e-3)[..., None]
    rgb = np.clip(rgb + 0.35 * (rgb - soft) * alpha[..., None], 0.0, 1.0)
    col, cov = cell_colors(rgb, alpha, block, block)
    col = np.where((cov > min_cover)[..., None], col, 0.0)
    base = np.zeros_like(rgb)
    up = np.repeat(np.repeat(col, block, 0), block, 1)
    base[: up.shape[0], : up.shape[1]] = up
    on = (base.max(-1) > 0).astype(np.float32)
    idx, has = word_cells(mat, tw, th)
    _, masks = text_atlas(tw, th)
    a = masks[idx] * has[..., None, None]
    tr, tc = idx.shape
    A = np.zeros((H, W), np.float32)
    A[: tr * th, : tc * tw] = a.transpose(0, 2, 1, 3).reshape(tr * th, tc * tw)
    A = (A * on * ink)[..., None]
    lum = (base @ np.array([0.2126, 0.7152, 0.0722], np.float32))[..., None]
    lighter = base + (1.0 - base) * (0.42 - 0.22 * np.clip(lum, 0, 1))
    darker = base * 0.70                                       # on near-white paper the type goes grey
    tint = mix(lighter, darker, smoothstep(0.62, 0.86, lum))
    out = base * (0.93 - 0.12 * A) + tint * A
    return np.clip(out, 0.0, 1.0)


def to_uint8(rgb):
    return (np.clip(rgb, 0, 1) * 255 + 0.5).astype(np.uint8)


def save_png(rgb, path):
    from PIL import Image
    Image.fromarray(to_uint8(rgb)).save(path)


# ============================================================================
#  scene + animation
# ============================================================================

BUTTERFLY_HOME = np.array([2.05, -1.25, 5.05])


class Scene:
    """The baked bouquet plus everything that changes over time."""

    def __init__(self, spacing=0.0055, seed=7, verbose=True, flowers="white", paper="pink"):
        t0 = time.time()
        if verbose:
            print(f"building bouquet ({flowers} roses, {paper} paper) ...", flush=True)
        self.spacing = spacing
        self.cloud = build_bouquet(spacing, seed, verbose=verbose, flowers=flowers, paper=paper)
        if verbose:
            print(f"  total {len(self.cloud):,d} points", flush=True)
        self.bake = bake_lighting(self.cloud, verbose=verbose)
        n = len(self.cloud)
        # reveal threshold with a little per-point dither so things dissolve in
        self.reveal = (self.cloud.order + 0.035 * hash01(n, 21)).astype(np.float32)
        self._rad_key, self._rad = None, None
        if verbose:
            print(f"  scene ready in {time.time() - t0:.1f}s", flush=True)

    def radiance(self, eye):
        key = tuple(np.round(np.asarray(eye, float), 5))
        if key != self._rad_key:
            self._rad, self._rad_key = shade(self.cloud, self.bake, np.asarray(eye)), key
        return self._rad

    def prepare_orbit(self, azimuths, **cam_kw):
        """Shade once per keyframe azimuth; frames in between interpolate (cheap)."""
        self._orbit_az = np.asarray(sorted(azimuths), float)
        self._orbit_rad = [shade(self.cloud, self.bake, orbit_camera(16, 16, azimuth=a, **cam_kw).eye)
                           .astype(np.float16) for a in self._orbit_az]

    def radiance_orbit(self, az):
        a = self._orbit_az
        i = int(np.clip(np.searchsorted(a, az) - 1, 0, len(a) - 2))
        f = float(np.clip((az - a[i]) / (a[i + 1] - a[i]), 0.0, 1.0))
        r0, r1 = self._orbit_rad[i], self._orbit_rad[i + 1]
        return (r0.astype(np.float32) * (1 - f) + r1.astype(np.float32) * f)

    def butterfly(self, t, cam, enter=(5.2, 7.2)):
        """The morpho at time t (seconds); None before it arrives."""
        if t < enter[0]:
            return None
        k = smoothstep(enter[0], enter[1], t)
        start = BUTTERFLY_HOME + np.array([2.6, -0.6, 2.2])
        bob = np.array([0.07 * math.sin(1.3 * t), 0.05 * math.sin(0.9 * t + 1), 0.09 * math.sin(1.7 * t)])
        ctrl = BUTTERFLY_HOME + np.array([0.9, -0.9, 0.2])
        p = (1 - k) ** 2 * start + 2 * (1 - k) * k * ctrl + k * k * BUTTERFLY_HOME + bob * k
        flap = 0.10 + 0.95 * (0.5 + 0.5 * math.sin(TAU * 2.2 * t)) ** 1.5
        return self.butterfly_cloud(p, cam, flap, wobble=0.12 * math.sin(0.7 * t))

    def butterfly_cloud(self, p, cam, flap, wobble=0.0):
        """Dorsal view toward the camera, head pointing up-left at the blooms."""
        right, upv = cam.R[0].astype(np.float64), cam.R[1].astype(np.float64)
        to_cam = normalize(cam.eye - p)
        heading = normalize(upv * 0.75 - right * (0.62 + wobble) - to_cam * 0.25)
        up_hint = normalize(to_cam + upv * 0.25)
        pts = butterfly_points(p, heading, up_hint, flap, 0.46, self.spacing * 0.8)
        return pts.finish()

    def frame(self, cam, T=10.0, t=None, butterfly=None, ss=1, exposure=0.8, sparkle=True, az=None):
        """Render one frame: reveal threshold T (>= 1 shows everything)."""
        rad = self.radiance(cam.eye) if az is None else self.radiance_orbit(az)
        c = self.cloud
        if T < 1.2:
            vis = self.reveal <= T
            pos, size, r, m = c.pos[vis], c.size[vis], rad[vis], c.mat[vis]
            if sparkle:
                age = T - self.reveal[vis]
                glint = np.clip(1.0 - age / 0.018, 0.0, 1.0) ** 2
                r = r + glint[:, None] * np.array([1.45, 1.30, 1.10], np.float32)   # warm sparkle
        else:
            pos, size, r, m = c.pos, c.size, rad, c.mat
        if butterfly is not None:
            bb = shade(butterfly, dict(shadow=np.ones((len(butterfly), len(LIGHTS)), np.float32),
                                       ao=np.ones(len(butterfly), np.float32)), cam.eye)
            pos = np.concatenate([pos, butterfly.pos])
            size = np.concatenate([size, butterfly.size])
            r = np.concatenate([r, bb])
            m = np.concatenate([m, butterfly.mat])
        return render_image(pos, size, r, cam, ss=ss, exposure=exposure, mats=m)


def ease(x):
    x = min(max(x, 0.0), 1.0)
    return x * x * (3 - 2 * x)


SWAY_DEG = 7.0


def timeline(t, reveal_time=7.0):
    """Reveal threshold and camera azimuth (a slow sway) at time t."""
    T = 1.02 * ease(t / reveal_time) ** 0.85
    az = SWAY_DEG * math.sin(TAU * t / 12.0)
    return T, az


# ============================================================================
#  outputs
# ============================================================================


def stylize(style, rgb, alpha, mat, glyph_cell=(5, 8)):
    if style == "ref":
        return ref_texture(rgb, alpha, mat)
    if style == "glyph":
        return mosaic(rgb, alpha, *glyph_cell)
    return rgb                                   # "smooth"


def parse_cell(text):
    w, h = (int(v) for v in text.lower().split("x"))
    return w, h


def render_stills(scene, args):
    cam = orbit_camera(args.width, args.height, distance=21.5)
    bf = scene.butterfly_cloud(BUTTERFLY_HOME, cam, 0.45)
    t0 = time.time()
    rgb, alpha, mat = scene.frame(cam, butterfly=bf, ss=args.ss, exposure=args.exposure)
    for style in args.styles.split(","):
        path = os.path.join(args.out, f"rose_bouquet_{args.flowers}-{args.paper}_{style}.png")
        save_png(stylize(style, rgb, alpha, mat, parse_cell(args.cell)), path)
        print(f"  wrote {path}", flush=True)
    print(f"  stills done in {time.time() - t0:.1f}s", flush=True)


_SCENE = None


def _video_frame(job):
    t, W, H, style, cell, exposure = job
    scene = _SCENE
    T, az = timeline(t)
    cam = orbit_camera(W, H, azimuth=az, distance=21.5)
    rgb, alpha, mat = scene.frame(cam, T=T, t=t, butterfly=scene.butterfly(t, cam), exposure=exposure, az=az)
    return to_uint8(stylize(style, rgb, alpha, mat, cell)).tobytes()


def render_video(scene, args):
    global _SCENE
    _SCENE = scene
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg not found on PATH - install it to render the video")
    W, H = args.video_width, args.video_width * 5 // 4
    W, H = W - W % 2, H - H % 2
    n = int(args.seconds * args.fps)
    jobs = [(i / args.fps, W, H, args.video_style, parse_cell(args.cell), args.exposure) for i in range(n)]
    t0 = time.time()
    scene.prepare_orbit(np.linspace(-SWAY_DEG, SWAY_DEG, 7), distance=21.5)
    print(f"  shaded 7 camera keyframes in {time.time() - t0:.1f}s", flush=True)
    path = os.path.join(args.out, f"rose_bouquet_{args.flowers}-{args.paper}_{args.video_style}.mp4")
    ff = subprocess.Popen(["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
                           "-s", f"{W}x{H}", "-r", str(args.fps), "-i", "-", "-c:v", "libx264",
                           "-preset", "veryfast", "-crf", "14" if args.video_style != "smooth" else "17",
                           "-pix_fmt", "yuv420p",
                           "-movflags", "+faststart", path], stdin=subprocess.PIPE)
    t0 = time.time()
    workers = max(1, min(args.workers, os.cpu_count() or 1))
    import multiprocessing as mp
    ctx = None
    if workers > 1 and "fork" in mp.get_all_start_methods():
        ctx = mp.get_context("fork")
    if ctx is not None:
        with ctx.Pool(workers) as pool:
            for i, buf in enumerate(pool.imap(_video_frame, jobs, chunksize=2)):
                ff.stdin.write(buf)
                _progress(i + 1, n, t0)
    else:
        for i, job in enumerate(jobs):
            ff.stdin.write(_video_frame(job))
            _progress(i + 1, n, t0)
    ff.stdin.close()
    ff.wait()
    print(f"\n  wrote {path}", flush=True)


# ============================================================================
#  the clip: the bouquet on top, this file's own code being typed underneath
# ============================================================================

# excerpts typed while the matching part grows: (first line, last line) of this file
CLIP_SNIPPETS = [
    ("    ang = psi + omega * w", "    grid = np.stack([r * np.cos(ang), r * np.sin(ang), z], -1)"),
    ("    for i in range(petals):", "                                 crinkle=0.006 * k, seed=i)"),
    ("    u = np.linspace(0.0, 1.0, nu)[:, None]", "    grid = np.stack([rho * np.cos(phi), rho * np.sin(phi), zz], -1)"),
    ("        # loop: a flattened ring", "        points.add(g, nrm, face, reverse, RIBBON_M, order0 + 0.03)"),
    ("        for wi, (t0, t1, ctrl) in enumerate(wings):", "            pts.add(grid, nrm, col * 0.9, uc, WING_M, order)"),
]
SYNTAX = dict(text=(214, 214, 214), keyword=(197, 134, 192), decl=(86, 156, 214), func=(220, 220, 170),
              cls=(78, 201, 176), const=(79, 193, 255), number=(181, 206, 168), string=(206, 145, 120),
              comment=(106, 153, 85), gutter=(96, 104, 114), gutter_hi=(200, 200, 200))
KEYWORDS = {"for", "in", "if", "elif", "else", "while", "return", "import", "from", "as", "with", "try",
            "except", "finally", "break", "continue", "pass", "yield", "and", "or", "not", "is", "raise",
            "global", "del", "assert"}
DECL = {"def", "class", "None", "True", "False", "self", "lambda"}
TOKEN_RE = re.compile(r"(#.*$)|('(?:\\.|[^'\\])*'|\"(?:\\.|[^\"\\])*\")|"
                      r"(\b\d+\.?\d*(?:[eE][-+]?\d+)?\b|\.\d+\b)|([A-Za-z_]\w*)|(\s+)|(.)")


def highlight(line):
    """Colour per character for one line of Python (VS Code dark palette)."""
    colors, last = [], None
    for m in TOKEN_RE.finditer(line):
        com, st, num, name, ws, _ = m.groups()
        if com:
            c = "comment"
        elif st:
            c = "string"
        elif num:
            c = "number"
        elif name:
            nxt = line[m.end():].lstrip()[:1]
            if name in DECL:
                c = "decl"
            elif name in KEYWORDS:
                c = "keyword"
            elif last == "def":
                c = "func"
            elif last == "class" or (name[0].isupper() and not name.isupper()):
                c = "cls"
            elif nxt == "(":
                c = "func"
            elif name.isupper() and len(name) > 1:
                c = "const"
            else:
                c = "text"
        else:
            c = "text"
        colors += [SYNTAX[c]] * len(m.group(0))
        if not ws:
            last = name
    return colors


def load_snippets():
    """The excerpts as (line number, text) lists, read from this very file."""
    with open(os.path.abspath(__file__), encoding="utf-8") as fh:
        src = fh.read().split("\n")
    out = []
    for first, last in CLIP_SNIPPETS:
        i = next(k for k, line in enumerate(src) if line.startswith(first))
        j = next(k for k in range(i, len(src)) if src[k].startswith(last))
        out.append([(k + 1, src[k]) for k in range(i, j + 1)])
    return out


class CodePanel:
    """Draws the typing editor: gutter, highlighted code, soft wraps and a cursor."""

    def __init__(self, width, height, windows, font_size=24, line_h=32, label="rose_bouquet.py"):
        from PIL import ImageFont
        self.W, self.H, self.line_h = width, height, line_h
        self.font = self.label_font = None
        for path in ("DejaVuSansMono.ttf", "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
                     "Menlo.ttc", "/System/Library/Fonts/Menlo.ttc", "consola.ttf", "cour.ttf"):
            try:
                self.font = ImageFont.truetype(path, font_size)
                self.label_font = ImageFont.truetype(path, int(font_size * 1.25))
                break
            except OSError:
                continue
        if self.font is None:
            self.font = self.label_font = ImageFont.load_default()
        self.cw = self.font.getlength("M")
        self.x0 = int(self.cw * 5.6)
        self.cols = int((width - self.x0 - 16) / self.cw)
        self.label = label
        self.blocks = []                    # per snippet: rows, cumulative typing cost, window
        for lines, (t0, t1) in zip(load_snippets(), windows):
            rows = []
            for num, text in lines:
                cols = highlight(text)
                indent = len(text) - len(text.lstrip(" "))
                first = True
                while True:                   # soft-wrap long lines like an editor does
                    width_ = self.cols if first else self.cols - indent - 4
                    piece, rest = text[:width_], text[width_:]
                    pad = 0 if first else indent + 4
                    rows.append((num if first else None, " " * pad + piece,
                                 [SYNTAX["text"]] * pad + cols[:len(piece)], indent if first else pad))
                    cols = cols[len(piece):]
                    text, first = rest, False
                    if not text:
                        break
            # typing cost: leading indentation is free (auto-indent), every other char costs 1
            costs, total = [], 0
            for _, txt, _, ind in rows:
                c = np.arange(1, len(txt) + 1) - min(ind, len(txt))
                costs.append(total + np.maximum(c, 0))
                total += max(len(txt) - ind, 0) + 2           # a little pause at each line end
            self.blocks.append((rows, costs, total, t0, t1))

    def draw(self, t):
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (self.W, self.H), (0, 0, 0))
        d = ImageDraw.Draw(img)
        d.text((int(self.cw * 1.2), 6), self.label, font=self.label_font, fill=(236, 236, 236))
        shown, cursor = [], None
        for bi, (rows, costs, total, t0, t1) in enumerate(self.blocks):
            if t < t0:
                break
            typed = total * min(1.0, (t - t0) / max(t1 - t0, 1e-3))
            if shown:
                shown.append((None, "", [], False))
            for (num, txt, cols, _), cst in zip(rows, costs):
                n = int(np.sum(cst <= typed)) if len(cst) else 0
                if len(cst) and cst[0] > typed and n == 0 and shown and cursor is not None:
                    break
                shown.append((num, txt[:n], cols[:n], True))
                cursor = len(shown) - 1
                if n < len(txt):
                    break
        top = 56
        cap = (self.H - top - 10) // self.line_h
        first = max(0, len(shown) - cap)
        blink = (t % 1.0) < 0.55 or any(b[3] <= t <= b[4] for b in self.blocks)
        for r, (num, txt, cols, _) in enumerate(shown[first:]):
            y = top + r * self.line_h
            hot = (first + r) == cursor
            if num is not None:
                g = f"{num:>4}"
                d.text((self.x0 - int(self.cw * 5.0), y), g, font=self.font,
                       fill=SYNTAX["gutter_hi"] if hot else SYNTAX["gutter"])
            x, i = self.x0, 0
            while i < len(txt):               # draw runs of one colour
                j = i
                while j < len(txt) and cols[j] == cols[i]:
                    j += 1
                d.text((x + i * self.cw, y), txt[i:j], font=self.font, fill=cols[i])
                i = j
            if hot and blink:
                cx = x + len(txt) * self.cw
                d.rectangle([cx, y + 3, cx + self.cw * 0.55, y + self.line_h - 5], fill=(230, 230, 230))
        return np.asarray(img)


def clip_schedule(reveal_time, enter):
    """Typing windows lined up with what is being revealed at that moment."""
    ts = np.linspace(0.0, reveal_time, 4000)
    T = np.array([timeline(x, reveal_time)[0] for x in ts])

    def at(v):
        return float(ts[np.argmax(T >= v)])

    marks = [0.3, at(0.30), at(0.62), at(0.86), enter[0], enter[1] + 1.0]
    windows, start = [], marks[0]
    for k in range(5):
        end = max(marks[k + 1], start + 1.4)
        windows.append((start, end))
        start = end
    return windows


_CLIP = None


def _clip_frame(job):
    t, args_ = job
    scene, panel, top_h, reveal_time, enter = _CLIP
    T, az = timeline(t, reveal_time)
    cam = orbit_camera(CLIP_W, top_h, azimuth=az, distance=20.8, target=(0.0, 0.0, 2.25))
    rgb, alpha, mat = scene.frame(cam, T=T, t=t, butterfly=scene.butterfly(t, cam, enter=enter),
                                  exposure=args_["exposure"], az=az if args_["orbit"] else None)
    top = to_uint8(stylize(args_["style"], rgb, alpha, mat))
    frame = np.zeros((CLIP_H, CLIP_W, 3), np.uint8)
    frame[:top_h] = top
    frame[top_h:] = panel.draw(t)
    return frame


CLIP_W, CLIP_H, CLIP_TOP = 1080, 1920, 1200


def render_clip(scene, args):
    """9:16 clip like the reference: bouquet reveal above, the code typing below."""
    global _CLIP
    if not shutil.which("ffmpeg"):
        sys.exit("ffmpeg not found on PATH - install it to render the clip")
    reveal_time = args.clip_seconds * 0.75
    enter = (reveal_time * 0.83, reveal_time * 0.83 + 2.2)
    panel = CodePanel(CLIP_W, CLIP_H - CLIP_TOP, clip_schedule(reveal_time, enter))
    t0 = time.time()
    scene.prepare_orbit(np.linspace(-SWAY_DEG, SWAY_DEG, 7), distance=20.8, target=(0.0, 0.0, 2.25))
    print(f"  shaded 7 camera keyframes in {time.time() - t0:.1f}s", flush=True)
    _CLIP = (scene, panel, CLIP_TOP, reveal_time, enter)
    opts = dict(exposure=args.exposure, style=args.video_style, orbit=True)
    stem = os.path.join(args.out, f"rose_bouquet_{args.flowers}-{args.paper}_clip")
    from PIL import Image
    Image.fromarray(_clip_frame((args.clip_seconds - 0.4, opts))).save(stem + ".png")
    print(f"  wrote {stem}.png", flush=True)
    n = int(args.clip_seconds * args.fps)
    jobs = [(i / args.fps, opts) for i in range(n)]
    ff = subprocess.Popen(["ffmpeg", "-y", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", "rgb24",
                           "-s", f"{CLIP_W}x{CLIP_H}", "-r", str(args.fps), "-i", "-", "-c:v", "libx264",
                           "-preset", "veryfast", "-crf", "15", "-pix_fmt", "yuv420p",
                           "-movflags", "+faststart", stem + ".mp4"], stdin=subprocess.PIPE)
    t0 = time.time()
    workers = max(1, min(args.workers, os.cpu_count() or 1))
    import multiprocessing as mp
    if workers > 1 and "fork" in mp.get_all_start_methods():
        with mp.get_context("fork").Pool(workers) as pool:
            for i, buf in enumerate(pool.imap(_clip_frame, jobs, chunksize=2)):
                ff.stdin.write(buf.tobytes())
                _progress(i + 1, n, t0)
    else:
        for i, job in enumerate(jobs):
            ff.stdin.write(_clip_frame(job).tobytes())
            _progress(i + 1, n, t0)
    ff.stdin.close()
    ff.wait()
    print(f"\n  wrote {stem}.mp4", flush=True)


def _progress(i, n, t0):
    el = time.time() - t0
    sys.stdout.write(f"\r  frame {i}/{n}  {el:5.0f}s elapsed, ~{el / i * (n - i):4.0f}s left ")
    sys.stdout.flush()


def play_terminal(scene, args):
    """Truecolor terminal playback: every cell is a letter of the material's name."""
    size = shutil.get_terminal_size((120, 50))
    rows = max(20, size.lines - 2)
    cols = min(size.columns - 1, int(rows * 1.6))
    rows = min(rows, int(cols / 1.6))
    px, py = 2, 4                              # pixels per character cell (cells are ~1:2)
    cam = orbit_camera(cols * px, rows * py, distance=21.5)
    # thin the cloud for speed: a terminal cell covers hundreds of points
    keep = hash01(len(scene.cloud), 77) < args.terminal_density
    c = scene.cloud
    pos, size_, reveal, mats = c.pos[keep], c.size[keep], scene.reveal[keep], c.mat[keep]
    rad = scene.radiance(cam.eye)[keep]
    grow = 1.0 / math.sqrt(args.terminal_density)
    words = {m: w for m, w in WORDS.items()}
    pad = " " * max(0, (size.columns - cols) // 2)
    out = sys.stdout
    out.write("\x1b[2J\x1b[?25l")
    try:
        t, fps = 0.0, 12.0
        clock = time.time()
        while t <= args.seconds:
            T, _ = timeline(t)
            vis = reveal <= T
            r = rad[vis]
            age = T - reveal[vis]
            r = r + (np.clip(1.0 - age / 0.03, 0, 1) ** 2)[:, None] * np.array([1.6, 1.15, 1.25], np.float32)
            p, s_, m = pos[vis], size_[vis] * grow, mats[vis]
            bf = scene.butterfly(t, cam)
            if bf is not None:
                bb = shade(bf, dict(shadow=np.ones((len(bf), len(LIGHTS)), np.float32),
                                    ao=np.ones(len(bf), np.float32)), cam.eye)
                p, s_ = np.concatenate([p, bf.pos]), np.concatenate([s_, bf.size])
                r, m = np.concatenate([r, bb]), np.concatenate([m, bf.mat])
            rgb, alpha, matbuf = render_image(p, s_, r, cam, relief=0.6, bloom=0.0,
                                              exposure=args.exposure, mats=m)
            col, cov = cell_colors(rgb, alpha, px, py)
            cm = matbuf[py // 2::py, px // 2::px][: col.shape[0], : col.shape[1]]
            c8 = to_uint8(np.clip(col * 1.1, 0, 1))
            lines = ["\x1b[H"]
            for y in range(col.shape[0]):
                parts = [pad]
                for x in range(col.shape[1]):
                    word = words.get(int(cm[y, x]))
                    if cov[y, x] < 0.4 or word is None:
                        parts.append(" ")
                        continue
                    rr, gg, bb_ = c8[y, x]
                    parts.append(f"\x1b[38;2;{rr};{gg};{bb_}m{word[(x + 3 * y) % len(word)]}")
                lines.append("".join(parts) + "\x1b[0m\n")
            out.write("".join(lines))
            out.flush()
            clock += 1.0 / fps
            time.sleep(max(0.0, clock - time.time()))         # hold the frame rate
            t += 1.0 / fps
            if args.loop and t > args.seconds:
                t = 0.0
    except KeyboardInterrupt:
        pass
    finally:
        out.write("\x1b[0m\x1b[?25h\n")


# ============================================================================
#  CLI
# ============================================================================


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", default="out", help="output folder (default: ./out)")
    ap.add_argument("--flowers", choices=sorted(FLOWER_SETS), default="white",
                    help="rose colourway: white (default) or mixed red and pink")
    ap.add_argument("--paper", choices=sorted(PAPER_STYLES), default="pink",
                    help="wrapping paper: pink (as in the reference, default) or ivory")
    ap.add_argument("--seed", type=int, default=7, help="arrangement seed")
    ap.add_argument("--spacing", type=float, default=0.0055,
                    help="petal sample spacing in world units; smaller = denser, slower (default 0.0055)")
    ap.add_argument("--width", type=int, default=1440)
    ap.add_argument("--height", type=int, default=1800)
    ap.add_argument("--ss", type=int, default=2, help="supersampling for stills (default 2)")
    ap.add_argument("--styles", default="ref",
                    help="comma list of still styles: ref (blocks + words, default), glyph, smooth")
    ap.add_argument("--cell", default="5x8", help="glyph cell WxH for the glyph style (default 5x8)")
    ap.add_argument("--exposure", type=float, default=0.8)
    ap.add_argument("--no-stills", action="store_true", help="skip the still images")
    ap.add_argument("--video", action="store_true", help="render the reveal animation to mp4 (needs ffmpeg)")
    ap.add_argument("--video-style", choices=("ref", "glyph", "smooth"), default="ref")
    ap.add_argument("--video-width", type=int, default=1080)
    ap.add_argument("--seconds", type=float, default=10.0)
    ap.add_argument("--fps", type=int, default=30)
    ap.add_argument("--workers", type=int, default=os.cpu_count() or 1)
    ap.add_argument("--clip", action="store_true",
                    help="render the 9:16 clip: bouquet on top, this file's code being typed below")
    ap.add_argument("--clip-seconds", type=float, default=20.0)
    ap.add_argument("--terminal", action="store_true", help="play the reveal in a truecolor terminal")
    ap.add_argument("--terminal-density", type=float, default=0.25,
                    help="fraction of points used in terminal mode (default 0.25)")
    ap.add_argument("--loop", action="store_true", help="loop the terminal animation")
    args = ap.parse_args()

    if args.terminal:
        scene = Scene(max(args.spacing, 0.008), args.seed, verbose=False, flowers=args.flowers,
                      paper=args.paper)
        play_terminal(scene, args)
        return
    os.makedirs(args.out, exist_ok=True)
    scene = Scene(args.spacing, args.seed, flowers=args.flowers, paper=args.paper)
    if not args.no_stills:
        render_stills(scene, args)
    if args.video:
        render_video(scene, args)
    if args.clip:
        render_clip(scene, args)


if __name__ == "__main__":
    main()
