"""Reading a picture of a phone's screen: which texts are where, and where the pointer is.

The texts are read by Tesseract, a text recognition program that runs on this computer: no AI service, nothing is sent
anywhere. Needs Pillow.
"""
import concurrent.futures
import dataclasses
import io
import subprocess

from PIL import Image, ImageChops, ImageOps, ImageStat

BLACK, WHITE = 0, 255
# Tesseract
TESSERACT = 'tesseract'
SPARSE_TEXT = '11'                 # its page mode for texts spread over a picture
TESSERACT_TIMEOUT_S = 30
TSV_COLUMNS = 12
TSV_LEFT, TSV_TOP, TSV_WIDTH, TSV_HEIGHT, TSV_CONFIDENCE, TSV_TEXT = range(6, TSV_COLUMNS)
MIN_CONFIDENCE = 40.0              # of 100
WHITE_TEXT_FROM, DARK_TEXT_TO = 185, 75    # brightness of white and of dark text; found on iOS buttons of both themes
# Words that belong together, in text heights, so it works on every screen size
WORD_GAP, ROW_SHIFT, SAME_PLACE = 1.2, 0.5, 0.6
EDGE_MARKS = ' .,:;|<>‹›«»•·*'     # what OCR adds around a text: arrows, dots, frames
QUOTES = str.maketrans('’‘“”', '\'\'""')
# The pointer: a round dot, 38 of 1620 pixels on an iPad
PIXEL_CHANGES = (30, 14)           # brightness difference that counts; on a wallpaper the pointer is see-through
BLOCK_PX = 4                       # the picture is looked at in blocks of this size
BLOCK_FILLED = 100                 # of 255: how much of a block must have changed
POINTER_SIZE = 0.014, 0.07         # of the screen's width
ROUND, FILLED = 0.6, 0.55          # least width/height (or height/width), least part of its box that a dot fills
SHIFT_OFF, LEVEL_OFF, SIZE_OFF = 0.5, 0.35, 0.4  # how far a pair of dots may be from the expected distance and alike
CHANGED_MAX = 0.05                 # of the screen: more is a video or an animation
# Whether two pictures show the same screen
SCREEN_CELLS = (48, 64)
CELL_CHANGE, CHANGED_CELLS_MAX = 24, 0.03
# Whether a text is still there: how much of its ink may differ, and how much of it must be visible beside the pointer
INK_CHANGE, INK_CHANGED_MAX, INK_SEEN_MIN = 30, 0.4, 0.5
SYMBOL_CONTRAST = 90               # between the darkest and the brightest pixel where a button with a symbol is


class ScreenError(Exception):
    pass


@dataclasses.dataclass(frozen=True)
class Text:
    """A text on the screen and its place in picture pixels."""
    text: str
    left: int
    top: int
    width: int
    height: int
    confidence: float
    words: tuple = ()  # the single words of a joined text

    @property
    def center(self):
        return self.left + self.width / 2, self.top + self.height / 2

    @property
    def area(self):
        """left, top, right, bottom"""
        return self.left, self.top, self.left + self.width, self.top + self.height


def join(words):
    left, top = min(w.left for w in words), min(w.top for w in words)
    right, bottom = max(w.left + w.width for w in words), max(w.top + w.height for w in words)
    return Text(' '.join(w.text for w in words), left, top, right - left, bottom - top,
                min(w.confidence for w in words), tuple(words))


def parse_tsv(tsv):
    """The words in Tesseract's TSV output that it is sure enough about."""
    words = []
    for line in tsv.splitlines()[1:]:
        columns = line.split('\t')
        if len(columns) < TSV_COLUMNS or not plain(columns[TSV_TEXT]):  # nothing, or only marks
            continue
        confidence = float(columns[TSV_CONFIDENCE])
        if confidence >= MIN_CONFIDENCE:
            left, top, width, height = (int(columns[i]) for i in (TSV_LEFT, TSV_TOP, TSV_WIDTH, TSV_HEIGHT))
            words.append(Text(columns[TSV_TEXT].strip(), left, top, width, height, confidence))
    return words


def join_words(words):
    """Words next to each other on one row, joined to the texts a person sees ("Aeroplane", "Mode")."""
    rows = []
    for word in sorted(words, key=lambda w: (w.top, w.left)):
        for row in rows:
            if abs(word.center[1] - row[0].center[1]) <= ROW_SHIFT * max(word.height, row[0].height):
                row.append(word)
                break
        else:
            rows.append([word])
    texts = []
    for row in rows:
        row.sort(key=lambda w: w.left)
        together = [row[0]]
        for word in row[1:]:
            gap = word.left - max(w.left + w.width for w in together)
            if gap <= WORD_GAP * max(word.height, *(w.height for w in together)):
                together.append(word)
            else:
                texts.append(join(together))
                together = [word]
        texts.append(join(together))
    return texts


def run_tesseract(picture, language=None):
    """Tesseract's TSV for a picture. The picture goes through a pipe: a screen can be private, so no file is left."""
    png = io.BytesIO()
    picture.save(png, 'PNG')
    command = [TESSERACT, 'stdin', 'stdout', '--psm', SPARSE_TEXT, *(['-l', language] if language else []), 'tsv']
    try:
        done = subprocess.run(command, input=png.getvalue(), capture_output=True, check=False,
                              timeout=TESSERACT_TIMEOUT_S)
    except FileNotFoundError as error:
        raise ScreenError('tesseract is not installed (Debian, Ubuntu: sudo apt install tesseract-ocr)') from error
    except subprocess.TimeoutExpired as error:
        raise ScreenError(f'tesseract took more than {TESSERACT_TIMEOUT_S} s') from error
    if done.returncode:
        said = done.stderr.decode(errors='replace').strip().splitlines()
        raise ScreenError(f'tesseract failed: {said[-1] if said else done.returncode}')
    return done.stdout.decode(errors='replace')


def read_texts(picture, language=None, tesseract=run_tesseract):
    """All texts of a screen picture, from the top.

    Read in several versions: inverted, white text only, dark text only, and by the strongest and the weakest colour,
    because Tesseract misses red text on dark grey ("Forget Device") and coloured text on white.
    """
    gray, colours = picture.convert('L'), picture.convert('RGB').split()
    strongest = ImageChops.lighter(ImageChops.lighter(*colours[:2]), colours[2])
    weakest = ImageChops.darker(ImageChops.darker(*colours[:2]), colours[2])
    versions = (ImageOps.invert(gray), ImageOps.invert(strongest), weakest,
                gray.point(lambda p: BLACK if p > WHITE_TEXT_FROM else WHITE),
                gray.point(lambda p: BLACK if p < DARK_TEXT_TO else WHITE))
    texts = []
    with concurrent.futures.ThreadPoolExecutor(len(versions)) as pool:
        for tsv in pool.map(lambda version: tesseract(version, language), versions):
            for text in join_words(parse_tsv(tsv)):
                if not any(same_text(text, known) for known in texts):
                    texts.append(text)
    return sorted(texts, key=lambda t: (t.top, t.left))


def same_text(one, other):
    near = SAME_PLACE * max(one.height, other.height)
    return plain(one.text) == plain(other.text) and all(abs(a - b) <= near for a, b in zip(one.center, other.center))


def plain(text):
    """A text without the differences that don't matter: case, spaces, curly quotes, marks around it."""
    return ' '.join(text.translate(QUOTES).casefold().split()).strip(EDGE_MARKS)


def find_text(texts, wanted, whole_only=False):
    """The texts that fit best, from the top: exactly `wanted`; else its words inside a longer text; else a part of one.
    With whole_only only the first kind."""
    wanted = plain(wanted)
    if not wanted:
        return []
    whole = [t for t in texts if plain(t.text) == wanted]
    if whole or whole_only:
        return whole
    count = len(wanted.split())
    runs = [join(t.words[i:i + count]) for t in texts for i in range(len(t.words) - count + 1)]
    inside = []
    for run in runs:
        if plain(run.text) == wanted and not any(same_text(run, known) for known in inside):
            inside.append(run)
    return inside or [t for t in texts if wanted in plain(t.text)]


# --- the pointer ---

@dataclasses.dataclass(frozen=True)
class Dot:
    """A round thing: its middle and its size, in picture pixels."""
    x: float
    y: float
    size: float

    @property
    def place(self):
        return self.x, self.y

    def distance(self, place):
        return max(abs(self.x - place[0]), abs(self.y - place[1]))


def changed(one, other, least):
    return ImageChops.difference(one, other).point(lambda p: WHITE if p > least else BLACK)


def find_pointer(before, moved, back, shift, near=None, reach=0):
    """(pointer, away) from three grey pictures: before, after a move of about `shift` pixels to the right (left if
    negative), and after the move back. Dots, or None: `pointer` if it isn't clear, `away` if it was hidden there.

    The pointer shows as two dots, `shift` apart: where it is, and where it was for a moment. A second hand or a
    blinking text cursor also comes and goes, but is no such pair. If there are more pairs, the one nearest to `near`
    is taken. iPadOS hides the pointer on buttons, so within `reach` of `near`, where it is expected, one dot is enough
    if it is there before and after the move.
    """
    for least in PIXEL_CHANGES:
        came_and_went = ImageChops.darker(changed(moved, before, least), changed(moved, back, least))
        came_and_went = ImageChops.darker(came_and_went, ImageOps.invert(changed(before, back, least)))
        dots = find_dots(came_and_went)
        found = [(rest, away) for rest in dots for away in dots if is_pair(rest, away, shift)]
        if near:
            found = found or [(dot, None) for dot in dots if dot.distance(near) <= reach
                              and contrast(before, dot) > contrast(moved, dot)]
            found = sorted(found, key=lambda pair: pair[0].distance(near))[:1]
        if len(found) == 1:
            return found[0]
    return None, None


def is_pair(rest, away, shift):
    size = max(rest.size, away.size)
    return (rest is not away and abs(away.x - rest.x - shift) <= SHIFT_OFF * abs(shift)
            and abs(away.y - rest.y) <= LEVEL_OFF * size and abs(away.size - rest.size) <= SIZE_OFF * size)


def find_dots(mask):
    """The round filled things in a black and white picture that are as big as a pointer."""
    columns, rows = max(1, mask.width // BLOCK_PX), max(1, mask.height // BLOCK_PX)
    blocks = mask.resize((columns, rows), Image.Resampling.BOX).tobytes()
    left = {(i % columns, i // columns) for i, filled in enumerate(blocks) if filled >= BLOCK_FILLED}
    if len(left) > CHANGED_MAX * columns * rows:
        return []
    dots = []
    while left:
        thing, edge = 0, [left.pop()]
        low_x, low_y = high_x, high_y = edge[0]
        while edge:
            x, y = edge.pop()
            thing += 1
            low_x, high_x, low_y, high_y = min(low_x, x), max(high_x, x), min(low_y, y), max(high_y, y)
            for block in ((x + dx, y + dy) for dx in (-1, 0, 1) for dy in (-1, 0, 1)):
                if block in left:
                    left.remove(block)
                    edge.append(block)
        wide, high = high_x - low_x + 1, high_y - low_y + 1
        at_the_side = low_x == 0 or high_x == columns - 1  # half of it may be outside
        round_enough = min(wide, high) >= ROUND * max(wide, high) or at_the_side and wide <= high
        if (round_enough and thing >= FILLED * wide * high
                and POINTER_SIZE[0] * mask.width <= max(wide, high) * BLOCK_PX <= POINTER_SIZE[1] * mask.width):
            middle = (low_x + high_x + 1) / 2
            if at_the_side and wide < high:
                middle = wide - high / 2 if low_x == 0 else columns - wide + high / 2
            dots.append(Dot(middle * BLOCK_PX, (low_y + high_y + 1) / 2 * BLOCK_PX, max(wide, high) * BLOCK_PX))
    return dots


def contrast(picture, dot):
    """How much a dot differs in brightness from what is around it."""
    inside = mean(picture, dot, dot.size / 4)
    around = [mean(picture, Dot(dot.x + dx * dot.size, dot.y + dy * dot.size, dot.size), dot.size / 4)
              for dx, dy in ((-1, 0), (1, 0), (0, -1), (0, 1))]
    return abs(inside - sum(around) / len(around))


def mean(picture, dot, half):
    x, y = min(max(dot.x, half), picture.width - half), min(max(dot.y, half), picture.height - half)
    return ImageStat.Stat(picture.crop((int(x - half), int(y - half), int(x + half) + 1, int(y + half) + 1))).mean[0]


def same_screen(one, other):
    """True while two pictures show the same screen; the clock, the pointer and small widgets may differ."""
    cells = [p.convert('L').resize(SCREEN_CELLS, Image.Resampling.BOX) for p in (one, other)]
    differ = sum(d > CELL_CHANGE for d in ImageChops.difference(*cells).tobytes())
    return differ <= CHANGED_CELLS_MAX * SCREEN_CELLS[0] * SCREEN_CELLS[1]


def same_place(seen, area, later):
    """True if the text in `area` of the picture `seen` still looks the same in the later pictures.

    `later` is [(picture, pointer)], the pointer a Dot or None. What a pointer covers is not compared, so there should
    be two pictures with the pointer in different places. False too if none shows enough of the text to tell.
    """
    left, top = max(0, int(area[0])), max(0, int(area[1]))
    right, bottom = min(seen.width, int(area[2])), min(seen.height, int(area[3]))
    if right <= left or bottom <= top:
        return False
    old = seen.convert('L').crop((left, top, right, bottom)).tobytes()
    ground = sorted(old)[len(old) // 2]  # the brightness most of the area has; the rest is ink
    ink = [abs(p - ground) > INK_CHANGE for p in old]
    clear = False
    for picture, pointer in later:
        new = picture.convert('L').crop((left, top, right, bottom)).tobytes()
        shown = differs = 0
        for i, (a, b) in enumerate(zip(old, new)):
            place = left + i % (right - left), top + i // (right - left)
            if pointer is None or pointer.distance(place) > pointer.size * 0.75:
                shown += ink[i]
                differs += abs(a - b) > INK_CHANGE
        enough = shown >= INK_SEEN_MIN * sum(ink)
        if differs > INK_CHANGED_MAX * (shown if enough else sum(ink)):
            return False
        clear = clear or enough
    return clear


def has_symbol(picture, place, half):
    """True if there is something to see at a place, such as the arrow of a back button."""
    low, high = picture.convert('L').crop((int(place[0] - half), int(place[1] - half), int(place[0] + half),
                                           int(place[1] + half))).getextrema()
    return high - low >= SYMBOL_CONTRAST
