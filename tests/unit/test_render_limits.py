"""The renderer runs on anonymous requests over content any git collaborator controls: every pathological
input must be cheap, bounded in output size, and the ordinary features must keep working."""

import threading
import time

import pytest

from obsidian_share.render.markdown import (
    MAX_HIGHLIGHT_CHARS,
    MAX_RENDER_CHARS,
    RenderContext,
    render_markdown,
)
from obsidian_share.web.public import _LruCache
from obsidian_share.web.viewmodels import MAX_TREE_DEPTH, build_tree


def timed(fn):
    started = time.perf_counter()
    result = fn()
    return result, time.perf_counter() - started


# --- size caps ---------------------------------------------------------------------------------------------
def test_an_oversized_note_is_replaced_by_a_notice_without_being_parsed():
    result, took = timed(lambda: render_markdown("&amp;" * (MAX_RENDER_CHARS), RenderContext()))
    assert "render-limit" in result.html and len(result.html) < 500 and took < 0.5
    huge, took = timed(lambda: render_markdown("x" * 2_000_000, RenderContext()))
    assert "render-limit" in huge.html and took < 0.5


def test_a_note_just_under_the_cap_still_renders():
    result = render_markdown("# Title\n\n" + "word " * 1000, RenderContext())
    assert "<h1" in result.html and "render-limit" not in result.html


def test_footnote_amplification_is_bounded():
    result, took = timed(lambda: render_markdown("[^a]" * 20_000 + "\n\n[^a]: x\n", RenderContext()))
    assert took < 3 and len(result.html) < 5_000_000


# --- task lists ---------------------------------------------------------------------------------------------
def test_long_task_lists_render_in_linear_time():
    result, took = timed(lambda: render_markdown("- [ ] a\n" * 8000, RenderContext()))
    assert took < 4.5, f"{took:.1f}s"
    assert result.html.count('class="task-list-item-checkbox"') == 8000
    assert 'class="contains-task-list"' in result.html and 'class="task-list-item"' in result.html


def test_task_lists_still_work_for_checked_nested_and_plain_items():
    html = render_markdown("- [x] done\n- [ ] todo\n  - [ ] sub\n- plain\n\n1. [X] numbered\n", RenderContext()).html
    assert html.count('type="checkbox"') == 4 and html.count('checked="checked"') == 2
    assert "<li>plain</li>" in html
    assert "- [ ]" not in html and "[ ]" not in html


# --- code highlighting -------------------------------------------------------------------------------------------
def test_small_fences_are_highlighted_and_unknown_languages_are_plain():
    py = render_markdown("```python\nimport os\nprint(1)\n```\n", RenderContext()).html
    assert 'class="language-python"' in py and "<span" in py
    unknown = render_markdown("```nosuchlang\n<b>x</b>\n```\n", RenderContext()).html
    assert "&lt;b&gt;x&lt;/b&gt;" in unknown and "<span" not in unknown
    assert '"language-' in unknown


def test_a_fence_the_lexer_could_choke_on_is_never_highlighted():
    big = "```autoit\n" + " " * (MAX_HIGHLIGHT_CHARS + 500) + "\n```\n"
    result, took = timed(lambda: render_markdown(big, RenderContext()))
    assert took < 3.0, f"{took:.1f}s"
    assert "<span" not in result.html and "<pre>" in result.html


def test_the_total_amount_of_highlighting_per_page_is_budgeted():
    fences = "".join(f"```autoit\n{' ' * (MAX_HIGHLIGHT_CHARS - 10)}\n```\n\n" for _ in range(60))
    _, took = timed(lambda: render_markdown(fences, RenderContext()))
    assert took < 3, f"{took:.1f}s"


# --- embeds ----------------------------------------------------------------------------------------------------
def test_embedded_text_is_budgeted_across_the_whole_page():
    big = "word " * 30_000  # 150 KB each
    notes = {f"big{i}": big for i in range(20)}
    ctx = RenderContext(
        resolve_note=lambda target: target if target in notes else None,
        read_note=lambda path: notes.get(path),
        max_embeds=20,
    )
    page = "".join(f"![[big{i}]]\n\n" for i in range(20))
    result, took = timed(lambda: render_markdown(page, ctx))
    assert took < 4, f"{took:.1f}s"
    assert len(result.html) < 1_000_000, "20 x 150 KB must not all be inlined"
    assert result.html.count('class="embed"') < 20 and "embed-missing" in result.html


# --- sidebar depth ------------------------------------------------------------------------------------------------
class _Rec:
    def __init__(self, path: str) -> None:
        self.path, self.title = path, path.rsplit("/", 1)[-1]


def test_very_deep_folders_do_not_break_the_tree():
    shallow = "/".join(["d"] * 5) + "/ok.md"
    deep = "/".join(["d"] * (MAX_TREE_DEPTH + 50)) + "/deep.md"
    root = build_tree([_Rec(shallow), _Rec(deep)])  # type: ignore[list-item]

    def depth(node) -> int:
        return 1 + max((depth(c) for c in node.children.values()), default=0)

    assert depth(root) <= MAX_TREE_DEPTH + 2
    assert any(True for _ in root.children.values()), "the shallow note is still listed"


# --- cache -------------------------------------------------------------------------------------------------------
def test_concurrent_requests_for_one_key_compute_once():
    cache: _LruCache[str] = _LruCache(8)
    calls = []
    barrier = threading.Barrier(8)

    def factory() -> str:
        calls.append(1)
        time.sleep(0.2)
        return "value"

    def hit() -> None:
        barrier.wait()
        assert cache.get_or_create(("k",), factory) == "value"

    threads = [threading.Thread(target=hit) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(10)
    assert len(calls) == 1, "single flight: concurrent misses must not all recompute"


def test_the_cache_is_bounded_by_weight_not_only_by_entry_count():
    cache: _LruCache[str] = _LruCache(1000, max_weight=100, weigher=len)
    for i in range(10):
        cache.get_or_create((i,), lambda i=i: "x" * 30)
    kept = sum(1 for i in range(10) if cache.peek((i,)) is not None)
    assert 1 <= kept <= 3, kept
    assert cache.peek((9,)) is not None, "the newest entry survives"


def test_a_failing_factory_does_not_wedge_the_key():
    cache: _LruCache[str] = _LruCache(4)
    with pytest.raises(RuntimeError):
        cache.get_or_create(("k",), lambda: (_ for _ in ()).throw(RuntimeError("boom")))
    assert cache.get_or_create(("k",), lambda: "fine") == "fine"


# --- the sanitizer is a second line of defence: test it directly, not only through markdown-it ---------------------
@pytest.mark.parametrize(
    "dirty,forbidden",
    [
        ('<a href="javascript:alert(1)">x</a>', "javascript:"),
        ('<a href="JaVaScRiPt:alert(1)">x</a>', "alert"),
        ('<a href="data:text/html,<script>alert(1)</script>">x</a>', "data:"),
        ('<a href="vbscript:msgbox(1)">x</a>', "vbscript"),
        ('<img src="javascript:alert(1)">', "javascript"),
        ('<p onclick="alert(1)">x</p>', "onclick"),
        ('<script>alert(1)</script>', "<script"),
        ('<svg onload="alert(1)"></svg>', "<svg"),
        ('<iframe src="https://evil.example"></iframe>', "<iframe"),
    ],
)
def test_the_sanitizer_alone_strips_active_content(dirty, forbidden):
    from obsidian_share.render.markdown import sanitize

    assert forbidden.lower() not in sanitize(dirty).lower()


def test_the_sanitizer_keeps_ordinary_markup_and_forces_a_safe_rel():
    from obsidian_share.render.markdown import sanitize

    out = sanitize('<p><a href="https://example.com/a?b=1">link</a> <strong>bold</strong></p>')
    assert 'href="https://example.com/a?b=1"' in out and "<strong>bold</strong>" in out and 'rel="noopener noreferrer"' in out


# --- the single-flight cache under failure and overwrite ----------------------------------------------------------------
def test_waiters_behind_a_failing_computation_still_compute_one_at_a_time():
    cache: _LruCache[str] = _LruCache(8)
    state = {"running": 0, "peak": 0, "calls": 0}
    guard = threading.Lock()
    barrier = threading.Barrier(8)

    def factory() -> str:
        with guard:
            state["running"] += 1
            state["peak"] = max(state["peak"], state["running"])
            state["calls"] += 1
            first = state["calls"] == 1
        time.sleep(0.15)
        with guard:
            state["running"] -= 1
        if first:
            raise RuntimeError("the first attempt fails")
        return "ok"

    def hit() -> None:
        barrier.wait()
        try:
            cache.get_or_create(("k",), factory)
        except RuntimeError:
            pass

    threads = [threading.Thread(target=hit) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(20)
    assert state["peak"] == 1, f"{state['peak']} computations ran at once for one key"
    assert state["calls"] == 2, "one failure, then exactly one successful computation shared by everyone"
    assert cache.peek(("k",)) == "ok"


def test_overwriting_an_entry_does_not_double_count_its_weight():
    cache: _LruCache[str] = _LruCache(10, max_weight=1000, weigher=len)
    with cache._lock:
        cache._store(("a",), "x" * 100, 100)
        cache._store(("a",), "y" * 100, 100)
        cache._store(("b",), "z" * 50, 50)
    assert cache.weight == 150 and cache.peek(("a",)) == "y" * 100
    assert cache.weight == sum(w for _v, w in cache._items.values())
