from pathlib import Path

from hyprvm.imgdiff import (
    StableVisible,
    image_diff,
    judge_pixel,
    png_facts,
    resolve_region,
    rows_diff_pct,
    write_rgb_png,
)


def solid(path: Path, w: int, h: int, rgb: tuple[int, int, int], dot: tuple[int, int, int] | None = None) -> None:
    rows = [bytes(rgb) * w for _ in range(h)]
    if dot:
        rows[0] = bytes(dot) + rows[0][3:]
    write_rgb_png(path, w, h, rows)


def test_png_roundtrip_facts(tmp_path: Path) -> None:
    p = tmp_path / "a.png"
    solid(p, 8, 4, (10, 20, 30))
    assert png_facts(p) == (8, 4, 1)


def test_image_diff(tmp_path: Path) -> None:
    a, b, c = tmp_path / "a.png", tmp_path / "b.png", tmp_path / "c.png"
    solid(a, 10, 10, (0, 0, 0))
    solid(b, 10, 10, (0, 0, 0), dot=(255, 255, 255))
    solid(c, 12, 10, (0, 0, 0))
    assert image_diff(a, a)["pixels_over"] == 0
    d = image_diff(a, b)
    assert d["pixels_over"] == 1
    assert d["max_diff"] == 255
    assert image_diff(a, c)["size_mismatch"] is True


def test_rows_diff_pct() -> None:
    same = [bytes(30)]
    assert rows_diff_pct(same, same) == 0.0
    other = [bytes([255]) * 30]
    assert rows_diff_pct(same, other, step=1) == 100.0


def test_stable_visible() -> None:
    t = StableVisible(min_pct=1.0, stable_pct=0.05, stable_ms=500)
    assert t.feed(0, 5.0, None) is False
    assert t.feed(200, 5.0, 0.0) is False
    assert t.feed(800, 5.0, 0.0) is True
    t2 = StableVisible(min_pct=1.0, stable_pct=0.05, stable_ms=500)
    t2.feed(0, 5.0, None)
    t2.feed(200, 5.0, 0.0)
    assert t2.feed(300, 0.0, 0.0) is False  # a blank frame restarts the clock


def test_judge_pixel_mean() -> None:
    ok, info = judge_pixel({"tolerance": 5}, (10, 10, 10), None, (12, 8, 10), {})
    assert ok
    assert isinstance(info, dict)
    assert info["got"] == "#0a0a0a"
    ok, _ = judge_pixel({"tolerance": 1}, (10, 10, 10), None, (20, 10, 10), {})
    assert not ok


def test_judge_pixel_saves_and_differs() -> None:
    saved: dict[str, tuple[int, ...]] = {}
    ok, _ = judge_pixel({"save_as": "first"}, (0, 0, 0), None, None, saved)
    assert ok
    assert saved["first"] == (0, 0, 0)
    ok, _ = judge_pixel({"differs_from": "first"}, (0, 0, 0), None, None, saved)
    assert not ok
    ok, _ = judge_pixel({"differs_from": "first"}, (200, 0, 0), None, None, saved)
    assert ok


def test_resolve_region_scales_layer() -> None:
    hypr = {
        "monitors": [{"id": 0, "name": "Virtual-1", "x": 0, "y": 0, "scale": 2.0}],
        "layers": {"Virtual-1": {"levels": {"2": [{"namespace": "bar", "x": 0, "y": 0, "w": 100, "h": 10}]}}},
    }
    rect, _info = resolve_region({"layer": "bar"}, hypr, 1000, 1000)
    assert rect == (0, 0, 200, 20)
    rect, info = resolve_region({"layer": "nope"}, hypr, 1000, 1000)
    assert rect is None
    assert "no layer" in info
