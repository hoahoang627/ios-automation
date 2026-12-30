"""screen.py: texts from Tesseract's output, choosing one, the pointer from three pictures, the same screen or not."""
import os
import shutil
import sys
import unittest
from unittest import mock

try:
    from PIL import Image, ImageDraw, ImageFont
except ImportError as error:
    raise unittest.SkipTest('drive.py needs Pillow: pip install pillow') from error

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import screen  # noqa: E402  pylint: disable=wrong-import-position

SIZE = 810, 1080
PAGE, ROW, INK, RED = (28, 28, 30), (58, 58, 60), (255, 255, 255), (255, 69, 58)  # iOS dark mode
LIGHT, BLUE = (255, 255, 255), (0, 122, 255)
POINTER_RADIUS, POINTER_GREY, SHIFT, REACH = 19, (120, 120, 122), 63, 65
SEE_THROUGH = tuple(c + 20 for c in PAGE)
PLACE, FAR = (400, 500), (700, 900)
NEAR_ENOUGH = 9
FONT_SIZE = 40
HEAD = 'level\tpage\tblock\tpar\tline\tword\tleft\ttop\twidth\theight\tconf\ttext'


def tsv(*words):
    """Tesseract's output for (text, left, top, width, height[, confidence])."""
    rows = ['\t'.join(map(str, (5, 1, 1, 1, 1, 1, *w[1:5], w[5] if len(w) > 5 else 95, w[0]))) for w in words]
    return '\n'.join([HEAD, *rows])


def texts(*words):
    return screen.join_words(screen.parse_tsv(tsv(*words)))


def names(found):
    return [t.text for t in found]


class TextTest(unittest.TestCase):
    CARD = (('Screen', 100, 100, 120, 30), ('Time', 230, 100, 80, 30), ('Request', 320, 100, 130, 30))
    TITLE = (('Bluetooth', 100, 300, 150, 30), ('Pairing', 260, 300, 100, 30), ('Request', 370, 300, 130, 30))

    def test_words_on_a_row_are_joined_and_columns_are_not(self):
        found = texts(('Aeroplane', 100, 100, 170, 30), ('Mode', 280, 104, 90, 26), ('Off', 700, 100, 50, 30),
                      ('Wi-Fi', 100, 200, 90, 30))
        self.assertEqual(sorted(names(found)), ['Aeroplane Mode', 'Off', 'Wi-Fi'])

    def test_unsure_words_and_marks_are_left_out(self):
        self.assertEqual(texts(('Wifi', 1, 1, 9, 9, 12), (' ', 1, 1, 9, 9)), [])
        self.assertEqual(texts(('|', 1, 1, 9, 30), ('About', 15, 1, 90, 30))[0].left, 15)

    def test_the_whole_text_comes_before_a_part(self):
        both = texts(*self.CARD, ('Request', 100, 500, 130, 30))
        self.assertEqual([t.top for t in screen.find_text(both, 'request')], [500])

    def test_whole_only_does_not_take_a_card_that_only_contains_the_word(self):
        self.assertEqual(screen.find_text(texts(*self.CARD), 'Request', whole_only=True), [])
        found = screen.find_text(texts(*self.CARD, *self.TITLE), 'Pairing Request')
        self.assertEqual(names(found), ['Pairing Request'])

    def test_words_inside_a_text_give_the_place_of_those_words(self):
        self.assertEqual(screen.find_text(texts(*self.TITLE), 'pairing')[0].center, (310, 315))

    def test_a_part_of_a_word_is_the_last_choice(self):
        self.assertEqual(names(screen.find_text(texts(('Bluetooth>', 1, 1, 90, 20)), 'tooth')), ['Bluetooth>'])

    def test_quotes_case_and_marks_do_not_matter(self):
        button = texts(('Don’t', 1, 1, 60, 20), ('Allow', 70, 1, 60, 20))
        self.assertTrue(screen.find_text(button, "don't allow", True))
        self.assertTrue(screen.find_text(texts(('General>', 1, 1, 60, 20)), 'General', True))
        self.assertEqual(screen.find_text(texts(*self.TITLE), ' '), [])

    def test_the_same_text_from_two_readings_is_one(self):
        read = screen.read_texts(Image.new('RGB', SIZE), tesseract=lambda *_: tsv(*self.TITLE))
        self.assertEqual(names(read), ['Bluetooth Pairing Request'])


class PointerTest(unittest.TestCase):
    """Three pictures as on the real iPad: a clock with a running second hand, a blinking text cursor, the pointer."""
    CLOCK, HAND = (600, 200), ((660, 170), (668, 185), (670, 200))
    CURSOR = 100, 300, 104, 360

    def shot(self, moment, *dots, colour=POINTER_GREY):
        picture = Image.new('RGB', SIZE, PAGE)
        draw = ImageDraw.Draw(picture)
        draw.line((*self.CLOCK, *self.HAND[moment]), fill=INK, width=3)
        if moment != 1:
            draw.rectangle(self.CURSOR, fill=BLUE)
        for x, y, radius in dots:
            draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=colour)
        return picture.convert('L')

    def find(self, rest=PLACE, away=None, near=None, shift=SHIFT, radius=POINTER_RADIUS, during=(), **kind):
        """rest or away False: hidden there by a button."""
        away = (rest[0] + shift, rest[1]) if away is None else away
        shots = [self.shot(moment, *([(*place, radius)] if place else []), *(during if moment == 1 else ()), **kind)
                 for moment, place in enumerate((rest, away, rest))]
        return screen.find_pointer(*shots, shift, near, REACH)[0]

    def assert_near(self, found, place):
        self.assertIsNotNone(found)
        self.assertLessEqual(found.distance(place), NEAR_ENOUGH)

    def test_the_pointer_is_found_beside_a_clock_and_a_text_cursor(self):
        self.assert_near(self.find(), PLACE)
        self.assert_near(self.find(shift=-SHIFT), PLACE)
        self.assert_near(self.find(colour=SEE_THROUGH), PLACE)
        self.assert_near(self.find(rest=(0, 500)), (0, 500))  # half of it outside

    def test_without_a_pointer_the_clock_and_the_cursor_are_not_taken_for_it(self):
        self.assertIsNone(self.find(rest=False, away=False))
        for place in (self.CLOCK, self.CURSOR[:2]):
            self.assertIsNone(self.find(rest=False, away=False, near=place))

    def test_only_round_things_are_dots(self):
        for shape, count in (((100, 100, 137, 137), 1), ((100, 100, 137, 111), 0), ((100, 100, 111, 137), 0)):
            mask = Image.new('L', SIZE)
            ImageDraw.Draw(mask).rectangle(shape, fill=screen.WHITE)
            self.assertEqual(len(screen.find_dots(mask)), count, shape)

    def test_too_big_or_far_too_many_changes_are_no_pointer(self):
        self.assertIsNone(self.find(radius=100))
        self.assertIsNone(self.find(during=((400, 800, 240),)))

    def test_one_dot_is_enough_only_where_the_pointer_is_expected(self):
        self.assertIsNone(self.find(away=False))
        self.assert_near(self.find(away=False, near=PLACE), PLACE)
        self.assertIsNone(self.find(away=False, near=FAR))
        self.assert_near(self.find(near=FAR), PLACE)  # both dots: sure, also where it isn't expected

    def test_a_dot_that_is_only_there_during_the_move_is_not_the_place(self):
        self.assertIsNone(self.find(rest=False, away=PLACE, near=PLACE))


class SameScreenTest(unittest.TestCase):
    def page(self, rows, shift=0):
        picture = Image.new('RGB', SIZE, PAGE)
        for row in range(rows):
            ImageDraw.Draw(picture).rectangle((60, 150 + row * 110 + shift, 750, 220 + row * 110 + shift), fill=INK)
        return picture

    def test_the_clock_and_the_pointer_may_differ(self):
        other = self.page(5)
        ImageDraw.Draw(other).ellipse((400, 400, 440, 440), fill=POINTER_GREY)
        ImageDraw.Draw(other).rectangle((0, 0, 60, 30), fill=INK)
        self.assertTrue(screen.same_screen(self.page(5), other))

    def test_another_page_or_a_scrolled_one_is_not_the_same(self):
        self.assertFalse(screen.same_screen(self.page(5), self.page(1)))
        self.assertFalse(screen.same_screen(self.page(5), self.page(5, shift=55)))


class SamePlaceTest(unittest.TestCase):
    ON, BESIDE_IT = screen.Dot(*PLACE, 38), screen.Dot(PLACE[0] + SHIFT, PLACE[1], 38)

    def button(self, text, pointer=None, ground=ROW):
        picture = Image.new('RGB', SIZE, ground)
        draw = ImageDraw.Draw(picture)
        draw.text(PLACE, text, INK, ImageFont.load_default(FONT_SIZE), 'mm')
        if pointer:
            x, y, radius = pointer.x, pointer.y, pointer.size / 2
            draw.ellipse((x - radius, y - radius, x + radius, y + radius), fill=POINTER_GREY)
        return picture

    def same(self, text, later, pointers=(BESIDE_IT, ON), ground=ROW):
        old = self.button(text)
        area = ImageDraw.Draw(old).textbbox(PLACE, text, ImageFont.load_default(FONT_SIZE), 'mm')
        return screen.same_place(old, area, [(self.button(later, p, ground), p) for p in pointers])

    def test_the_pointer_and_a_light_highlight_do_not_matter(self):
        lighter = tuple(c + 20 for c in ROW)
        for text in ('Bluetooth', 'OK', 'On'):
            for pointers in ((self.BESIDE_IT, self.ON), (None, None)):
                for ground in (ROW, lighter):
                    with self.subTest(text=text, pointers=pointers, ground=ground):
                        self.assertTrue(self.same(text, text, pointers, ground))

    def test_another_text_or_none_is_noticed_also_a_short_one(self):
        for old, new in (('Bluetooth', 'Aeroplane'), ('Bluetooth', ''), ('OK', 'No'), ('OK', ''), ('On', 'Off')):
            with self.subTest(old=old, new=new):
                self.assertFalse(self.same(old, new))

    def test_a_text_that_no_picture_shows_is_not_sure(self):
        self.assertFalse(self.same('OK', 'OK', pointers=(self.ON, self.ON)))
        self.assertFalse(screen.same_place(self.button('OK'), (900, 0, 950, 20), [(self.button('OK'), None)]))

    def test_a_symbol(self):
        self.assertTrue(screen.has_symbol(self.button('<'), PLACE, 15))
        self.assertFalse(screen.has_symbol(self.button('', self.ON), PLACE, 15))


class TesseractTest(unittest.TestCase):
    def test_without_tesseract_it_says_what_to_install(self):
        with mock.patch.object(screen, 'TESSERACT', 'no-such-program'), \
                self.assertRaisesRegex(screen.ScreenError, 'apt install'):
            screen.read_texts(Image.new('RGB', SIZE))

    @unittest.skipUnless(shutil.which(screen.TESSERACT), 'tesseract is not installed')
    def test_it_reads_buttons_in_the_colours_ios_uses(self):
        for text, ink, back in (('Bluetooth', INK, PAGE), ('Forget Device', RED, ROW), ('Forget Device', RED, LIGHT),
                                ('General', PAGE, LIGHT), ('Connect Now', BLUE, LIGHT), ('Allow', LIGHT, BLUE)):
            with self.subTest(text=text, ink=ink, back=back):
                picture = Image.new('RGB', SIZE, back)
                ImageDraw.Draw(picture).text(PLACE, text, ink, ImageFont.load_default(FONT_SIZE), 'mm')
                found = screen.find_text(screen.read_texts(picture), text, whole_only=True)
                self.assertEqual(len(found), 1)
                self.assertLessEqual(max(abs(a - b) for a, b in zip(found[0].center, PLACE)), NEAR_ENOUGH)


if __name__ == '__main__':
    unittest.main()
