"""Screen-driven return to the stock XD-A8500 internal Library after USB."""
import hashlib
import time


LIBRARY = "f9c5f0be2d3c42d1504a5d403819f4a9d24c222ec00d7471d2b639dc0d682b81"
FAVORITES = "0ca621e942a3f197fd63a647a81eb260f40276a52a4c10c50ce8ffca344d5314"
WAITING = "97b7639f5158ddade43e40482c23f7203d91096e04ddc5c2dbc7c1ca4ab40bd6"
LOADING = {
    "74cf6379aa6e975ed6bc879e3168d141ea8b86861b85ef508e90caef13fc28e2",
    "c577e328bb5a8c83df17f3bccb0fd66a79b6650a899524c26e5e6702ad3d1c47",
}


def digest(im, bounds):
    return hashlib.sha256(im.crop(bounds).tobytes()).hexdigest()


def library_state(im):
    """Classify the pinned ROM UI using the actual CI screenshot regions."""
    if im.size != (528, 320):
        return "unknown"
    if digest(im, (130, 145, 400, 175)) in LOADING:
        return "loading"
    title = digest(im, (0, 0, 180, 18))
    if title == FAVORITES:
        return "favorites"
    if title != LIBRARY:
        return "unknown"
    if digest(im, (0, 275, 528, 320)) == WAITING:
        return "waiting"

    def border(y):
        return sum(max(im.getpixel((x, y))) < 50 for x in range(80, 448)) > 300

    if (any(border(y) for y in range(72, 81)) and
            any(border(y) for y in range(239, 248))):
        return "guidance"
    # The selected tab expands to about 116 pixels. Its left edge, not its
    # center or its overlap with another tab, identifies the selected tab.
    for x in range(528):
        if sum(g > r + 45 and g > b + 10 for r, g, b in
               (im.getpixel((x, y)) for y in range(19, 54))) > 5:
            return f"tab-{min(7, round(x / 58))}"
    return "unknown"


def return_to_internal_library(shot, press, wait, timeout=240, *,
                               classify=library_state, now=time.monotonic,
                               report=print):
    """Wait for the guest to leave PC Link; navigate by screen, not poll count.

    A busy firmware can ignore keys for many seconds. Wait for a state change
    or a bounded cooldown before retrying; never send navigation into Loading.
    """
    deadline = now() + timeout
    previous = None
    entered = now()
    last_key = None
    attempts = 0
    polls = 0
    while now() < deadline:
        state = classify(shot(f"installed-nav-{polls}"))
        polls += 1
        if state != previous:
            report(f"post-disconnect: {previous} -> {state}")
            previous, entered, last_key, attempts = state, now(), None, 0
        age = now() - entered
        if state == "tab-0" and age >= 2:
            return
        if state in ("loading", "unknown", "tab-0"):
            wait(2)
            continue
        # First allow the ROM to complete its automatic detach transition.
        # In the failed run the waiting screen persisted for four captures.
        delay = 8 if state == "waiting" else 2
        cooldown = 15 if state == "waiting" else 6
        if age < delay or (last_key is not None and now() - last_key < cooldown):
            wait(2)
            continue
        if state == "waiting":
            key = "esc"  # Back/List, as the waiting screen instructs.
        elif state == "favorites":
            key = "f8"   # Favorites/Library toggle, whenever Favorites appears.
        elif state == "guidance":
            key = "ret"
        elif state.startswith("tab-"):
            tab = int(state[4:])
            # Try the shorter cyclic route. If the ROM does not wrap at
            # an edge, repeated lack of progress switches the direction.
            key = "right" if tab >= 4 else "left"
            if attempts >= 2:
                key = "left" if key == "right" else "right"
        else:
            wait(2)
            continue
        report(f"post-disconnect: {state}, press {key} (attempt {attempts + 1})")
        last_key = now()
        attempts += 1
        press(key)
    raise RuntimeError(f"internal Library tab not reached after disconnect (last state={previous})")

