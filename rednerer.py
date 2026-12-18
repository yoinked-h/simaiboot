import bisect
import requests # type: ignore
import json
import math
from pathlib import Path
from tqdm import tqdm
import pyglet
from pyglet import gl
import sys
# if linux not testing
TESTING = 'linux' not in sys.platform
print(f"TESTING: {TESTING}")
from slidegen import get_generator
from simaisharpwrapper.wrapper import SimaisharpWrapper
from simaisharpwrapper.chart import Chart, Note_Style
import trig


def HEXTOTUPLE(h) -> tuple[int, int, int]:
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))  # type: ignore


#gl.glClearColor(0, 0, 0, 1)
RES = 350
HRES = RES // 2
HEIGHT, WIDTH = RES, RES
COLORS = {
    "note": HEXTOTUPLE("FF62C1"),
    "each": HEXTOTUPLE("FFE100"),
    "slide": HEXTOTUPLE("06CDFB"),
    "touch": HEXTOTUPLE("5CDCF8"),
    "break": HEXTOTUPLE("E16005"),
    "holdline": HEXTOTUPLE("73FC66"),
    "mine": HEXTOTUPLE("4140BC"),
}
LAYER_SLIDE, LAYER_TRACER, LAYER_TAP, LAYER_HOLD, LAYER_TOUCH = 1, 2, 3, 4, 5
LAYER_SPAN = 1_000_000

class LayerOrder:
    def __init__(self, span: int = LAYER_SPAN):
        self.span = span
        self.count = {}

    def next(self, layer: int):
        n = self.count.get(layer, 0)
        self.count[layer] = n + 1 #increment per note/slide arrow
        slot = n % (self.span - 1) + 1 #wrap in case of overflow
        return pyglet.graphics.Group(order=layer * self.span - slot) #older sprite will have higher group

wrapper = SimaisharpWrapper()
data = Path('maidata.txt').read_text(encoding='utf-8')
test_chart = wrapper.deserialize(data, chart_key=6, convert_to_obj=True)

if not isinstance(test_chart, Chart):
    raise Exception("failed to deserialize chart")
malformat = json.loads(Path('nodes_boundingbox.json').read_text(encoding='utf-8'))

def fix(malformatted):
    fixed = {}
    for el in malformatted['zones']:
        el['center'] = (el['center'][0], 1 - el['center'][1])
        fixed[el['code']] = el
    return fixed

JSONDAT = fix(malformat)
if not TESTING:
    pyglet.options['headless'] = True
if TESTING:
    global window
    window = pyglet.window.Window(RES, RES)

# NOTE_SPEED = 1.5
# TOUCH_BASE_SEPARATION = 15
# TOUCH_HOLD_ARC_STEPS = 32
# SLIDE_STEP_DISTANCE = 20.0
# TIME_FROM_SPAWN_TO_RING = 1 / NOTE_SPEED
# GROW_PERCENTAGE = 0.5
PLAY_AREA_RADIUS = 150
# TOUCH_HOLD_RADIUS = 25
# CIRCLE_RADIUS = 12
# HOLD_LINE_WIDTH = 5
# NOTE_LURCH = 0.2
# SLIDE_ARROW_LEN = 12
# SLIDE_ARROW_THICK = 10
# TOUCHSLIDE_ANGLE_SEP = math.radians(36)
const_settings = {
    "note_speed": 1.5,
    "ddr": False,
    "reference_bpm": 120.0,
    "touch_base_separation": 11,
    "touch_hold_arc_steps": 32,
    "slide_step_distance": 0.098017*PLAY_AREA_RADIUS, #side length of a 32-gon
    # add after
    "grow_percentage": 0.5,
    # play area is fixed
    "touch_hold_radius": 25,
    "circle_radius": 12,
    # "hold_line_width": 5,
    "note_lurch": 0.25,
    'sensor_thickness': 1,
    # "slide_arrow_len": 12,
    # "slide_arrow_thick": 10,
    "touchslide_angle_sep": math.radians(36),
    "sprite_scale": PLAY_AREA_RADIUS/480
}
const_settings['time_from_spawn_to_ring'] = 1 / const_settings['note_speed']
# Approach distance is measured in beats at the reference tempo, so the
# wall-clock lead time scales inversely with the chart's current BPM.
const_settings['beats_from_spawn_to_ring'] = const_settings['time_from_spawn_to_ring'] * const_settings['reference_bpm'] / 60.0
CENTER = (HRES, HRES)
# CENTER = (0,0)
# PLAY_AREA_RADIUS = 1
GOAL_POSITIONS = [
    trig.vec_add((PLAY_AREA_RADIUS * math.cos(2 * (i / 8) * math.pi + (math.pi / 8)),
                  PLAY_AREA_RADIUS * math.sin(2 * (i / 8) * math.pi + (math.pi / 8))), CENTER)
    for i in range(8)
]

def get_touch_note_loc(note):
    key = f"{'xabcde'[note.location.group]}{note.location.index+1}"
    cen = JSONDAT[key]['center'] #0-1
    loc = trig.vec_mul(cen, PLAY_AREA_RADIUS*2)
    loc = trig.vec_add(loc, ((RES - PLAY_AREA_RADIUS*2)/2, (RES - PLAY_AREA_RADIUS*2)/2))
    return loc

GOAL_POSITIONS = GOAL_POSITIONS[::-1]
GOAL_POSITIONS = GOAL_POSITIONS[6:] + GOAL_POSITIONS[:6]


def draw_sensors(memory, batch, thickness=1, group=None):
    if thickness <= 0:
        return
    for _, v in JSONDAT.items():
        verts = v['coordinates']
        for i in range(len(verts)):
            x1, y1 = verts[i] #0-1
            x2, y2 = verts[(i+1)%len(verts)]
            x1 = x1 * PLAY_AREA_RADIUS * 2 + (RES - PLAY_AREA_RADIUS*2)/2
            y1 = (1-y1) * PLAY_AREA_RADIUS * 2 + (RES - PLAY_AREA_RADIUS*2)/2
            x2 = x2 * PLAY_AREA_RADIUS * 2 + (RES - PLAY_AREA_RADIUS*2)/2
            y2 = (1-y2) * PLAY_AREA_RADIUS * 2 + (RES - PLAY_AREA_RADIUS*2)/2
            memory.append(
                pyglet.shapes.Line(
                    x1, y1, x2, y2,
                    color=(75,75,75,255),
                    thickness=thickness,
                    batch=batch,
                    group=group
                )
            )


class TempoMap:
    """Piecewise-constant tempo from chart.timing_changes.

    Beats accumulate at tempo/60 per second, so a note's approach progress
    (measured in beats) automatically speeds up / slows down when the BPM
    changes mid-flight, while still arriving exactly at its hit time.
    """

    def __init__(self, timing_changes, reference_bpm: float = 120.0):
        changes = sorted(timing_changes or [], key=lambda tc: tc.time)
        self.times = [float(tc.time) for tc in changes]
        self.tempos = [float(tc.tempo) for tc in changes]
        self.reference_bpm = float(reference_bpm) if reference_bpm else 120.0
        # Cumulative beats (in reference-tempo seconds) at each change.
        self._warped_at_change = []
        warped = 0.0
        for i, t in enumerate(self.times):
            if i > 0:
                warped += (t - self.times[i - 1]) * self.tempos[i - 1] / self.reference_bpm
            self._warped_at_change.append(warped)

    def warp(self, time: float) -> float:
        """Map wall-clock seconds to reference-tempo seconds (beats * 60/ref_bpm)."""
        if not self.times:
            return float(time)
        idx = bisect.bisect_right(self.times, time) - 1
        if idx < 0:
            # Before the first change: extrapolate with the first tempo.
            return self._warped_at_change[0] + (time - self.times[0]) * self.tempos[0] / self.reference_bpm
        return self._warped_at_change[idx] + (time - self.times[idx]) * self.tempos[idx] / self.reference_bpm

    def unwarp(self, warped_time: float) -> float:
        """Inverse of warp(): reference-tempo seconds -> wall-clock seconds."""
        if not self.times:
            return float(warped_time)
        idx = bisect.bisect_right(self._warped_at_change, warped_time) - 1
        if idx < 0:
            return self.times[0] + (warped_time - self._warped_at_change[0]) * self.reference_bpm / self.tempos[0]
        return self.times[idx] + (warped_time - self._warped_at_change[idx]) * self.reference_bpm / self.tempos[idx]

    def bpm_at(self, time: float) -> float:
        if not self.times:
            return self.reference_bpm
        idx = bisect.bisect_right(self.times, time) - 1
        return self.tempos[max(idx, 0)]


def get_note_visual_state(time: float, hit_time: float, goal_pos: tuple[float, float], visible_until: float, keep_at_center_before_spawn: bool = False,
                          time_to_spawn=None, circle_rad=None, grow_percent=None, lurch=None, tempo_map=None):
    if time_to_spawn is None:
        time_to_spawn = const_settings['time_from_spawn_to_ring']
    if circle_rad is None:
        circle_rad = const_settings['circle_radius']
    if grow_percent is None:
        grow_percent = const_settings['grow_percentage']
    if lurch is None:
        lurch = const_settings['note_lurch']
    if tempo_map is not None:
        # Measure the approach in warped (beat) time so BPM changes
        # mid-flight change the note's speed.
        time = tempo_map.warp(time)
        hit_time = tempo_map.warp(hit_time)
        visible_until = tempo_map.warp(visible_until)
    spawn_time = hit_time - time_to_spawn
    if time > visible_until:
        return None
    startloc = trig.vec_lerp(CENTER, goal_pos, lurch)
    if time < spawn_time:
        if not keep_at_center_before_spawn:
            return None
        return startloc, circle_rad

    time_to_goal = hit_time - time
    percent = 1 - (time_to_goal / time_to_spawn)
    if percent < grow_percent:
        radius = circle_rad * (1 + ((percent - grow_percent) / (1 - grow_percent)))
        pos = startloc
    else:
        adjusted_percent = (percent - grow_percent) / (1 - grow_percent)
        radius = circle_rad
        pos = trig.vec_lerp(startloc, goal_pos, adjusted_percent)

    if time >= hit_time:
        return goal_pos, circle_rad

    return pos, radius


def hue_rotate(color: tuple[int, int, int, int], angle: float) -> tuple[int, int, int, int]:
    if len(color) == 3:
        color = (color[0], color[1], color[2], 255)
    r, g, b, a = color
    angle_rad = math.radians(angle)
    cos_a = math.cos(angle_rad)
    sin_a = math.sin(angle_rad)

    r_new = r * (cos_a + (1 - cos_a) / 3) + g * ((1 - cos_a) / 3 - sin_a / math.sqrt(3)) + b * ((1 - cos_a) / 3 + sin_a / math.sqrt(3))
    g_new = r * ((1 - cos_a) / 3 + sin_a / math.sqrt(3)) + g * (cos_a + (1 - cos_a) / 3) + b * ((1 - cos_a) / 3 - sin_a / math.sqrt(3))
    b_new = r * ((1 - cos_a) / 3 - sin_a / math.sqrt(3)) + g * ((1 - cos_a) / 3 + sin_a / math.sqrt(3)) + b * (cos_a + (1 - cos_a) / 3)

    return int(r_new), int(g_new), int(b_new), a

def get_note_color(note, noteset):
    if note.style & Note_Style.Mine:
        return COLORS["mine"]
    if note.type == 4:
        return COLORS["break"]
    if noteset.is_each:
        return COLORS["each"]
    if note.type == 3 or len(note.slide_path) > 0:
        return COLORS["slide"]
    if note.type == 1 or note.location.group != 0:
        return COLORS["touch"]
    return COLORS["note"]


def set_alpha_color(color: tuple[int, int, int], alpha: float) -> tuple[int, int, int, int]:
    return (color[0], color[1], color[2], int(alpha * 255))

def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def _get_generator_length(generator_obj) -> float:
    if hasattr(generator_obj, "total_len"):
        return max(float(generator_obj.total_len), 0.0)
    if hasattr(generator_obj, "total_length"):
        return max(float(generator_obj.total_length), 0.0)
    if hasattr(generator_obj, "get_length"):
        return max(float(generator_obj.get_length()), 0.0)
    return 0.0


def _build_slide_segment_data(slide_path):
    segment_data = []
    total_length = 0.0
    for segment in slide_path.segments:
        if segment.slide_type == 11:
            # Fan notes are rendered as three straight paths:
            # end lane -1, end lane, end lane +1.
            base_vertices = list(segment.vertices)
            end_location = base_vertices[-1]
            fan_generators = []
            fan_lengths = []
            for index_offset in (-1, 0, 1):
                fan_vertices = list(base_vertices)
                fan_vertices[-1] = trig.Location((end_location.index + index_offset) % 8, end_location.group)
                fan_generator = get_generator(0)(fan_vertices)
                fan_generators.append(fan_generator)
                fan_lengths.append(_get_generator_length(fan_generator))

            center_length = fan_lengths[1] if len(fan_lengths) > 1 else 0.0
            segment_data.append((fan_generators, center_length))
            total_length += center_length
            continue
        generator = get_generator(segment.slide_type)(segment.vertices)
        # print(f"verts: {segment.vertices}, type: {segment.slide_type}, generator: {generator}")
        length = _get_generator_length(generator)
        segment_data.append((generator, length))
        total_length += length
    return segment_data, total_length


def _sample_slide_path(segment_data, total_length: float, t: float):
    if len(segment_data) == 0:
        return None

    def _sample_generators(generators, local_t: float):
        if isinstance(generators, list):
            return [generator.get_point(local_t) for generator in generators]
        return [generators.get_point(local_t)]

    t = _clamp01(t)
    if total_length <= 0:
        return _sample_generators(segment_data[-1][0], t)

    target_len = t * total_length
    traversed = 0.0
    for generator, segment_len in segment_data:
        next_traversed = traversed + segment_len
        if target_len <= next_traversed or segment_len <= 0:
            local_t = 0.0 if segment_len <= 0 else (target_len - traversed) / segment_len
            return _sample_generators(generator, _clamp01(local_t))
        traversed = next_traversed

    return _sample_generators(segment_data[-1][0], 1.0)


def _get_slide_step_size(total_length: float, slidestep=None) -> float:
    if slidestep is None:
        slidestep = const_settings['slide_step_distance']
    if total_length <= 0:
        return 1.0
    return min(1.0, slidestep / total_length)


SKIN_DIR = "Skin/"

SLIDE_DIR = SKIN_DIR + "slide/"
SLIDE={"slide" : pyglet.image.load(SLIDE_DIR + "slide.png"),
    "each" : pyglet.image.load(SLIDE_DIR + "slide_each.png"),
    "break" : pyglet.image.load(SLIDE_DIR + "slide_break.png"),
    "mine" : pyglet.image.load(SLIDE_DIR + "slide_mine.png")}
for _, i in SLIDE.items():
    i.anchor_x = i.width // 2
    i.anchor_y = i.height // 2

def _draw_slide_triangle(memory, batch, pos: tuple[float, float], rot: float, color="slide", alpha=1.0, group=None):
    slide = pyglet.sprite.Sprite(SLIDE[color], x=pos[0], y= pos[1], batch=batch, group=group)
    slide.rotation = -math.degrees(rot)-180
    slide.opacity = int(alpha * 255)
    slide.scale = const_settings["sprite_scale"]
    memory.append(slide)

STAR={"slide" : pyglet.image.load(SLIDE_DIR + "star.png"),
    "each" : pyglet.image.load(SLIDE_DIR + "star_each.png"),
    "break" : pyglet.image.load(SLIDE_DIR + "star_break.png"),
    "mine" : pyglet.image.load(SLIDE_DIR + "star_mine.png")}

STAR_DOUBLE = {"slide" : pyglet.image.load(SLIDE_DIR + "star_double.png"),
    "each" : pyglet.image.load(SLIDE_DIR + "star_double_each.png"),
    "break" : pyglet.image.load(SLIDE_DIR + "star_double_break.png"),
    "mine" : pyglet.image.load(SLIDE_DIR + "star_double_mine.png")}
for _, i in (*STAR.items(), *STAR_DOUBLE.items()):
    i.anchor_x = i.width // 2
    i.anchor_y = i.height // 2

def _draw_star(memory, batch, pos: tuple[float, float], color=COLORS["slide"], index=0, scale=1.0, double=False, group=None):
    key = next((k for k, v in COLORS.items() if v == color), "slide") #convert color tuple to color cname
    star = pyglet.sprite.Sprite((STAR_DOUBLE if double else STAR)[key], x=pos[0], y= pos[1], batch=batch, group=group)
    star.rotation = 22.5 + index * 45
    star.scale = const_settings["sprite_scale"]*scale
    memory.append(star)

def _draw_tracer_star(memory, batch, pos: tuple[float, float], color="slide", rot=0, scale=1.0, group=None):
    star = pyglet.sprite.Sprite(STAR[color], x=pos[0], y= pos[1], batch=batch, group=group)
    star.rotation = -math.degrees(rot)-180-22.5
    star.scale = const_settings["sprite_scale"]*scale
    memory.append(star)

TOUCH_DIR = SKIN_DIR + "touch/"
TOUCH={"touch" : pyglet.image.load(TOUCH_DIR + "touch.png"),
    "each" : pyglet.image.load(TOUCH_DIR + "touch_each.png"),
    "break" : pyglet.image.load(TOUCH_DIR + "touch_break.png"),
    "mine" : pyglet.image.load(TOUCH_DIR + "touch_mine.png"),
    "hold0" : pyglet.image.load(TOUCH_DIR + "touchhold_0.png"),
    "hold1" : pyglet.image.load(TOUCH_DIR + "touchhold_1.png"),
    "hold2" : pyglet.image.load(TOUCH_DIR + "touchhold_2.png"),
    "hold3" : pyglet.image.load(TOUCH_DIR + "touchhold_3.png")}
for _, i in TOUCH.items():
    i.anchor_x = i.width // 2
    i.anchor_y = i.height - 17

def _draw_touch_triangle(memory, batch, pos: tuple[float, float], rot: float, color=COLORS["touch"], group=None, hold_index=None):
    if hold_index is not None:
        key = f"hold{hold_index}"
    else:
        key = next((k for k, v in COLORS.items() if v == color[:3]), "touch") #convert color tuple to color cname
    touch = pyglet.sprite.Sprite(TOUCH[key], x=pos[0], y= pos[1], batch=batch, group=group)
    touch.rotation = -(math.degrees(rot)+90)
    touch.opacity = color[3] if len(color) == 4 else 255
    touch.scale = const_settings["sprite_scale"]
    memory.append(touch)

TOUCH_POINT={"touch" : pyglet.image.load(TOUCH_DIR + "touch_point.png"),
    "each" : pyglet.image.load(TOUCH_DIR + "touch_point_each.png"),
    "break" : pyglet.image.load(TOUCH_DIR + "touch_point_break.png"),
    "mine" : pyglet.image.load(TOUCH_DIR + "touch_point_mine.png")}
for _, i in TOUCH_POINT.items():
    i.anchor_x = i.width // 2
    i.anchor_y = i.height // 2

def _draw_touch_point(memory, batch, pos: tuple[float, float], color=COLORS["touch"], group=None):
    key = next((k for k, v in COLORS.items() if v == color), "touch") #convert color tuple to color cname
    point = pyglet.sprite.Sprite(TOUCH_POINT[key], x=pos[0], y= pos[1], batch=batch, group=group)
    point.scale = const_settings["sprite_scale"]
    memory.append(point)

TAP_DIR = SKIN_DIR + "tap/"
TAP = {"note" : pyglet.image.load(TAP_DIR + "tap.png"),
    "each" : pyglet.image.load(TAP_DIR + "tap_each.png"),
    "break" : pyglet.image.load(TAP_DIR + "tap_break.png"),
    "mine" : pyglet.image.load(TAP_DIR + "tap_mine.png")}
for _, i in TAP.items():
    i.anchor_x = i.width // 2
    i.anchor_y = i.height // 2

def _draw_tap(memory, batch, pos: tuple[float, float], color=COLORS["note"], index=0, scale = 1.0, group=None):
    key = next((k for k, v in COLORS.items() if v == color), "note") #convert color tuple to color cname
    tap = pyglet.sprite.Sprite(TAP[key], x=pos[0], y= pos[1], batch=batch, group=group)
    tap.rotation = 22.5 + index * 45
    tap.scale = const_settings["sprite_scale"]*scale
    memory.append(tap)

HOLD_DIR = SKIN_DIR + "hold/"
def _slice_hold(img):
    w, h = img.width, img.height
    offset = int(round(70.4367))
    body_height = max(h - 2 * offset, 1)
    regions = {
        "head": img.get_region(0, h - offset, w, offset),
        "body": img.get_region(0, offset, w, body_height),
        "tail": img.get_region(0, 0, w, offset)
    }
    regions["head"].anchor_x = regions["head"].width // 2
    regions["head"].anchor_y = 0

    regions["body"].anchor_x = regions["body"].width // 2
    regions["body"].anchor_y = 0

    regions["tail"].anchor_x = regions["tail"].width // 2
    regions["tail"].anchor_y = offset
    return regions

HOLD = {"note" : _slice_hold(pyglet.image.load(HOLD_DIR + "hold.png")), #im hating this already
    "each" : _slice_hold(pyglet.image.load(HOLD_DIR + "hold_each.png")),
    "break" : _slice_hold(pyglet.image.load(HOLD_DIR + "hold_break.png")),
    "mine" : _slice_hold(pyglet.image.load(HOLD_DIR + "hold_mine.png"))}

def _draw_hold(memory, batch, start_pos, end_pos, color=COLORS["note"], index=0, scale = 1.0, group=None):
    key = next((k for k, v in COLORS.items() if v == color), "note")
    parts = HOLD[key]
    dx, dy = start_pos[0] - end_pos[0], start_pos[1] - end_pos[1]
    length = math.hypot(dx, dy)
    rotation = 22.5 + index * 45

    head = pyglet.sprite.Sprite(parts["head"], x=start_pos[0], y=start_pos[1], batch=batch, group=group)
    head.rotation = rotation
    head.scale = const_settings["sprite_scale"]*scale

    body = pyglet.sprite.Sprite(parts["body"], x=start_pos[0], y=start_pos[1], batch=batch, group=group)
    body.rotation = 22.5 + index * 45 - 180
    body.scale_x = const_settings["sprite_scale"]*scale
    body.scale_y = max(length, 0) / parts["body"].height

    tail = pyglet.sprite.Sprite(parts["tail"], x=end_pos[0], y=end_pos[1], batch=batch, group=group)
    tail.rotation = rotation
    tail.scale = const_settings["sprite_scale"]*scale
    memory.append(body)
    memory.append(head)
    memory.append(tail)


def render(time, chart: Chart, overrides=None):
    if TESTING:
        global window
    if not TESTING:
        window = pyglet.window.Window(RES, RES)
    if overrides is None or not overrides:
        overrides = {}
    settings = const_settings.copy()
    settings.update(overrides)
    settings['time_from_spawn_to_ring'] = 1 / settings['note_speed']
    settings['beats_from_spawn_to_ring'] = settings['time_from_spawn_to_ring'] * settings['reference_bpm'] / 60.0
    # "ddr": scale note approach speed by BPM (tempo map). When off, an
    # empty TempoMap is the identity, i.e. the original fixed lead time.
    if settings.get('ddr'):
        tempo_map = TempoMap(getattr(chart, 'timing_changes', None), reference_bpm=settings['reference_bpm'])
    else:
        tempo_map = TempoMap(None, reference_bpm=settings['reference_bpm'])
    warped_time = tempo_map.warp(time)
    window.switch_to()
    window.clear()
    batch = pyglet.graphics.Batch()
    memory = []
    layers = LayerOrder()
    memory.append(pyglet.shapes.Rectangle(0, 0, RES, RES, color=(0, 0, 0, 255), batch=batch, group=pyglet.graphics.Group(-2)))
    chart_list = sorted(chart, key=lambda ns: ns.time)
    chart_times = [ns.time for ns in chart_list]
    draw_sensors(memory, batch, thickness=settings['sensor_thickness'], group=pyglet.graphics.Group(-1))
    for g_pos in GOAL_POSITIONS:
        memory.append(pyglet.shapes.Circle(g_pos[0], g_pos[1], 5, color=(255, 255, 255, 255), batch=batch, group=pyglet.graphics.Group(-1)))
    # Notes can spawn earlier than the nominal lead time when the BPM drops
    # mid-flight, so scan a generous window and let the warped-time checks
    # in get_note_visual_state / below decide visibility.
    end_idx = bisect.bisect_right(chart_times, tempo_map.unwarp(warped_time + settings['time_from_spawn_to_ring']))
    for noteset in chart_list[:end_idx]:
        for note in noteset:
            hold_end_time = noteset.time + note.length
            if len(note.slide_path) > 0:
                for slp in note.slide_path:
                    hold_end_time += slp.delay + slp.duration
            if time > hold_end_time:
                continue

            g_pos = GOAL_POSITIONS[note.location.index]
            color = get_note_color(note, noteset)
            DO_TOUCH_SLIDE_EXCEPTION = False
            if TESTING:
                print(note)
            if (note.type == 1 or ((note.type == 2 or note.type == 3) and note.location.group != 0)) and (time <= (noteset.time + note.length)): #touch
                touch_point_group = layers.next(LAYER_TOUCH)   # created first, so on top
                touch_group = layers.next(LAYER_TOUCH)
                tloc = get_touch_note_loc(note)
                time_to_goal = tempo_map.warp(noteset.time) - warped_time
                tpercent = 1-(time_to_goal / settings['time_from_spawn_to_ring'])
                percent = (max(tpercent - 0.5, 0)*2) ** 2
                if percent > 1:
                    percent = 1
                if note.length > 0: #touch hold ring
                    # Calculate hold progress for fill circle
                    hold_duration = hold_end_time - noteset.time
                    hold_progress = max(0, min(1, (time - noteset.time) / hold_duration)) if hold_duration > 0 else 0
                    
                    circle_radius = settings['touch_hold_radius'] 
                    memory.append(pyglet.shapes.Circle(tloc[0], tloc[1], circle_radius, color=(255,255,255, 51), batch=batch, group=touch_group))
                    
                    # Draw fill circle clockwise (starting from top, -90 degrees)
                    if hold_progress > 0:
                        # Create arc by drawing many small lines in a circle
                        arc_steps = max(1, int(hold_progress * settings['touch_hold_arc_steps']))
                        for step in range(arc_steps):
                            angle1 = math.pi / 2 - (step / settings['touch_hold_arc_steps']) * 2 * math.pi
                            angle2 = math.pi / 2 - ((step + 1) / settings['touch_hold_arc_steps']) * 2 * math.pi
                            
                            x1 = tloc[0] + circle_radius * math.cos(angle1)
                            y1 = tloc[1] + circle_radius * math.sin(angle1)
                            x2 = tloc[0] + circle_radius * math.cos(angle2)
                            y2 = tloc[1] + circle_radius * math.sin(angle2)
                            
                            memory.append(
                                pyglet.shapes.Line(
                                    x1, y1, x2, y2,
                                    color=(255,255,255,255),
                                    thickness=2,
                                    batch=batch,
                                    group=touch_group
                                )
                            )
                    
                if len(note.slide_path) == 0: #normal touch
                    _draw_touch_point(memory, batch, tloc, color=color, group=touch_point_group)
                    for edge_idx in range(4):
                        angle = -(edge_idx / 4) * math.pi * 2
                        if note.length > 0:
                            angle += math.pi/4
                        offset = (math.cos(angle) * settings['touch_base_separation'], math.sin(angle) * settings['touch_base_separation'])
                        # Interpolate tip from spawn position to tloc based on percent
                        tip = trig.vec_lerp(trig.vec_add(tloc, offset), tloc, percent)
                        # Base vertices perpendicular to offset direction
                        if percent == 0:
                            color= set_alpha_color(color, tpercent*2) #type: ignore
                        # Draw touch
                        _draw_touch_triangle(memory, batch, tip, angle, color=color, group=touch_group, hold_index=edge_idx if note.length > 0 else None)
                    continue 
                else: #touch slide
                    # print("slide touch", note.slide_path)
                    DO_TOUCH_SLIDE_EXCEPTION = True
                    for edge_idx in range(5): # pentagon
                        angle = (edge_idx / 5) * math.pi * 2
                        offset = (math.cos(angle) * settings['touch_base_separation'], math.sin(angle) * settings['touch_base_separation'])
                        tip = trig.vec_lerp(trig.vec_add(tloc, offset), tloc, percent)
                        perp_angle = angle + math.pi / 2
                        perp_offset = (math.cos(perp_angle) * settings['touch_base_separation'], math.sin(perp_angle) * settings['touch_base_separation'])
                        # angled away by TOUCHSLIDE_ANGLE_SEP
                        left_base = trig.vec_add(tip, trig.vec_add(trig.vec_mul(offset, math.cos(settings['touchslide_angle_sep'])) , trig.vec_mul(perp_offset, math.sin(settings['touchslide_angle_sep']))))
                        right_base = trig.vec_add(tip, trig.vec_sub(trig.vec_mul(offset, math.cos(settings['touchslide_angle_sep'])) , trig.vec_mul(perp_offset, math.sin(settings['touchslide_angle_sep']))))
                        if percent == 0:
                            color= set_alpha_color(color, tpercent*2) #type: ignore
                        memory.append(
                            pyglet.shapes.Line(
                                tip[0],
                                tip[1],
                                left_base[0],
                                left_base[1],
                                color=color,
                                thickness=2,
                                batch=batch,
                            )
                        )
                        memory.append(
                            pyglet.shapes.Line(
                                tip[0],
                                tip[1],
                                right_base[0],
                                right_base[1],
                                color=color,
                                thickness=2,
                                batch=batch,
                            )
                        )
                        memory.append(
                            pyglet.shapes.Line(
                                left_base[0],
                                left_base[1],
                                right_base[0],
                                right_base[1],
                                color=color,
                                thickness=2,
                                batch=batch,
                            )
                        )
        
                    
                
            if (note.type == 2 or (note.length > 0)) and note.location.group == 0 and not DO_TOUCH_SLIDE_EXCEPTION : #hold
                hold_group = layers.next(LAYER_HOLD)
                start_state = get_note_visual_state(time, noteset.time, g_pos, hold_end_time, time_to_spawn=settings['time_from_spawn_to_ring'], circle_rad=settings['circle_radius'], grow_percent=settings['grow_percentage'], lurch=settings['note_lurch'], tempo_map=tempo_map)
                end_state = get_note_visual_state(time, hold_end_time, g_pos, hold_end_time, keep_at_center_before_spawn=True, time_to_spawn=settings['time_from_spawn_to_ring'], circle_rad=settings['circle_radius'], grow_percent=settings['grow_percentage'], lurch=settings['note_lurch'], tempo_map=tempo_map)
                if start_state is None or end_state is None:
                    
                    continue
                start_pos, radius = start_state
                end_pos, _ = end_state
                _draw_hold(memory, batch, start_pos, end_pos, color, note.location.index, radius/const_settings["circle_radius"], hold_group)
                continue
            if note.type == 3 or len(note.slide_path) > 0: #slide
                star_group = layers.next(LAYER_TAP)
                note_state = get_note_visual_state(time, noteset.time, g_pos, hold_end_time, time_to_spawn=settings['time_from_spawn_to_ring'], circle_rad=settings['circle_radius'], grow_percent=settings['grow_percentage'], lurch=settings['note_lurch'], tempo_map=tempo_map)
                if note_state is not None and time < noteset.time and not DO_TOUCH_SLIDE_EXCEPTION:
                    pos, radius = note_state
                    _draw_star(memory, batch, pos, color=color, index=note.location.index, scale=radius/settings['circle_radius'], double=len(note.slide_path) > 1, group=star_group)

                elapsed_since_hit = time - noteset.time
                for slide_path in note.slide_path:
                    segment_data, total_length = _build_slide_segment_data(slide_path)
                    if len(segment_data) == 0:
                        continue

                    if elapsed_since_hit < 0:
                        passed_t = -1.0
                    elif elapsed_since_hit < slide_path.delay:
                        passed_t = 0.0
                    elif slide_path.duration <= 0:
                        passed_t = 1.0
                    else:
                        passed_t = _clamp01((elapsed_since_hit - slide_path.delay) / slide_path.duration)
                    if passed_t >= 1.0:
                        continue
                    percentage_of_way_to_ring = _clamp01(1 + (tempo_map.warp(time) - tempo_map.warp(noteset.time)) / (settings['time_from_spawn_to_ring'] / 2))
                    step_size = _get_slide_step_size(total_length, slidestep=settings['slide_step_distance'])
                    arrow_t = max(0.0, step_size)

                    while arrow_t <= 1.0 + 1e-6:
                        if arrow_t > passed_t + 1e-6:
                            sample = _sample_slide_path(segment_data, total_length, min(arrow_t, 1.0))
                            if sample is not None:
                                cname = "slide"
                                if slide_path.type == 4:
                                    cname = "break"
                                elif noteset.is_slide_each:
                                    cname = "each"
                                for sample_pos, sample_rot in sample:
                                    world_pos = trig.vec_add(sample_pos, CENTER)
                                    _draw_slide_triangle(memory, batch, world_pos, sample_rot, color=cname, alpha=percentage_of_way_to_ring, group=layers.next(LAYER_SLIDE))
                        arrow_t += step_size

                    if elapsed_since_hit >= 0:
                        sample = _sample_slide_path(segment_data, total_length, passed_t)
                        if sample is not None:
                            for sample_pos, sample_rot in sample:
                                world_pos = trig.vec_add(sample_pos, CENTER)
                                cname = "slide"
                                if slide_path.type == 4:
                                    cname = "break"
                                elif noteset.is_slide_each:
                                    cname = "each"
                                scale = _clamp01(elapsed_since_hit / slide_path.delay) * 1.5
                                _draw_tracer_star(memory, batch, world_pos, color=cname, rot=sample_rot, scale=scale, group=layers.next(LAYER_TRACER))

                    if slide_path.segments[-1].slide_type == 11: #fan
                        current_slide = math.ceil(passed_t * len(slide_path.segments)) - 1
                        fanprog = _clamp01((passed_t * len(slide_path.segments)) - (len(slide_path.segments) - 1))
                        startverts = []
                        fanstart = GOAL_POSITIONS[slide_path.segments[-1].vertices[0].index]
                        if current_slide < (len(slide_path.segments) - 1): # not fan
                            startverts.append(fanstart)
                            startverts.append(fanstart)
                            startverts.append(fanstart)
                        else:
                            startverts.append(trig.vec_lerp(fanstart, GOAL_POSITIONS[(slide_path.segments[-1].vertices[1].index + 1) % 8], fanprog))
                            startverts.append(trig.vec_lerp(fanstart, GOAL_POSITIONS[slide_path.segments[-1].vertices[1].index], fanprog))
                            startverts.append(trig.vec_lerp(fanstart, GOAL_POSITIONS[slide_path.segments[-1].vertices[1].index - 1], fanprog))

                        startverts.append(GOAL_POSITIONS[slide_path.segments[-1].vertices[1].index - 1])
                        startverts.append(GOAL_POSITIONS[slide_path.segments[-1].vertices[1].index])
                        startverts.append(GOAL_POSITIONS[(slide_path.segments[-1].vertices[1].index + 1) % 8])
                        
                        cname = "slide"
                        if slide_path.type == 4:
                            cname = "break"
                        elif len(note.slide_path) >= 2:
                            cname = "each"
                        
                        memory.append(pyglet.shapes.Polygon(
                            *startverts,
                            color=(*COLORS[cname],100),
                            batch=batch, 
                            group=layers.next(LAYER_SLIDE)
                        ))
                continue

            note_state = get_note_visual_state(time, noteset.time, g_pos, noteset.time, time_to_spawn=settings['time_from_spawn_to_ring'], circle_rad=settings['circle_radius'], grow_percent=settings['grow_percentage'], lurch=settings['note_lurch'], tempo_map=tempo_map)
            if note_state is None:
                continue
            pos, radius = note_state
            tap_group = layers.next(LAYER_TAP)
            _draw_tap(memory, batch, pos, color, note.location.index, scale=radius/const_settings["circle_radius"], group=tap_group)
    batch.draw()
    
    window.flip()
    
    return pyglet.image.get_buffer_manager().get_color_buffer().get_image_data()




FPS = 30

def main(chtxt, overrides=None):
    Path('.generating.lock').touch()
    data = r"&inote_6=(120){4}," + chtxt + ",(120){4},,E"
    test_chart = wrapper.deserialize(data, chart_key=6, convert_to_obj=True)

    if not isinstance(test_chart, Chart):
        raise Exception("failed to deserialize chart")
    endtime = test_chart.finish_timing
    imgs = []
    for i in tqdm(range(0, int(endtime * FPS))):
        imgs.append(render(i/FPS, test_chart, overrides=overrides))
    import numpy as np
    def np_ify(img):
        return np.flipud(np.frombuffer(img.get_data(), dtype=np.uint8).reshape(img.height, img.width, 4))
    import imageio
    npimgs = [np_ify(img) for img in imgs]
    imageio.mimwrite('output.mp4', npimgs, fps=FPS) # type: ignore
    Path('.generating.lock').unlink()
    return "output.mp4"
# TX = ",4h[4:1]pp5b[4:1],,"
# TX = "1p1[8:1],1p2[8:1],1p3[8:1],1p4[8:1],1p5[8:1],1p6[8:1],1p7[8:1],1p8[8:1]"
TX = "1-5[8:1],2-6[8:1],3m-7[8:1],4-8[8:1]/5-1[8:1],6-2[8:1]b,7b-3b[8:1],8b-4[8:1]*-2[8:1]b"
# TX = "1h[8:1],2h[8:1],3h[8:1],4h[8:1]/5h[8:1],6bh[8:1],7h,8h,1mh[8:1]"
# TX = "1-5[8:1]/8,2-7[8:1]/3-6[8:1], 4-8[8:1]/5-1[60#8:1],6-1[8:1]*-8[8:1],2-6[8:1]*-4b[8:1],3b-7[8:1]*-7[8:1],4-1[8:1]`5-8[8:1],2-4[8:1]*-6[8:1]/7-5[8:1]*-3[8:1]"

if TESTING:
    main(TX)
    exit()

import asyncio
import discord, json
import os # default module
from dotenv import load_dotenv # type: ignore
from dataclasses import dataclass
from collections import deque
from itertools import count

load_dotenv() # load all the variables from the env file
bot = discord.Bot()

@bot.entry_point_command(handler=2, name="launch", description="Launch NotGeki")
async def launch(ctx: discord.ApplicationContext):
    await ctx.response.launch_activity()

@dataclass
class RenderJob:
    job_id: int
    simai_data: tuple[str, dict] # (simai string, cparams dict)
    future: asyncio.Future


render_queue: asyncio.Queue[RenderJob] = asyncio.Queue()
render_worker_task: asyncio.Task | None = None
queued_job_ids: deque[int] = deque()
active_job_id: int | None = None
job_id_counter = count(1)


def get_job_position(job_id: int) -> tuple[int | None, bool]:
    if active_job_id == job_id:
        return 1, True

    for idx, queued_id in enumerate(queued_job_ids):
        if queued_id == job_id:
            base = 2 if active_job_id is not None else 1
            return base + idx, False

    return None, False


async def render_worker() -> None:
    global active_job_id
    while True:
        job = await render_queue.get()
        try:
            active_job_id = job.job_id
            if queued_job_ids and queued_job_ids[0] == job.job_id:
                queued_job_ids.popleft()
            result = await asyncio.to_thread(main, job.simai_data[0], overrides=job.simai_data[1])
            if not job.future.done():
                job.future.set_result(result)
        except Exception as exc:
            if not job.future.done():
                job.future.set_exception(exc)
        finally:
            if active_job_id == job.job_id:
                active_job_id = None
            render_queue.task_done()

@bot.event
async def on_ready():
    global render_worker_task
    if render_worker_task is None or render_worker_task.done():
        render_worker_task = asyncio.create_task(render_worker())
    print(f"{bot.user} ready")

@bot.slash_command(name="simai_render", description="pass raw simai, e.g. `7h[4:1]/1h[4:1],5,5,5,5,` defaults to 120 bpm and 4 subdiv")
async def simai_render(ctx: discord.ApplicationContext, simai_data: str, cparams: str = None):
    if cparams is None:
        cparams = r"{}"
    try:
        ovrds = json.loads(cparams)
    except json.JSONDecodeError:
        ovrds = False
    ovrd_msg = f"(with {len(ovrds)} custom parameters)" if ovrds else "(cparams failed)"
    job_id = next(job_id_counter)
    queued_job_ids.append(job_id)
    queue_position, _ = get_job_position(job_id)
    temp_embed = discord.Embed(
        title="render queue",
        description=f"maimai queue, position #{queue_position}",
        image="https://files.catbox.moe/6o59ey.gif",
        color=0xDA70D6,
    )
    await ctx.respond(embed=temp_embed)
    original_message = await ctx.interaction.original_response()
    future: asyncio.Future = asyncio.get_running_loop().create_future()
    await render_queue.put(RenderJob(job_id=job_id, simai_data=(simai_data, ovrds), future=future))
    try:
        last_position = queue_position
        last_rendering_state = False
        while True:
            try:
                result = await asyncio.wait_for(asyncio.shield(future), timeout=1.5)
                break
            except TimeoutError:
                position, is_rendering = get_job_position(job_id)
                if position is None:
                    continue
                if position != last_position or is_rendering != last_rendering_state:
                    if is_rendering:
                        await original_message.edit(
                            embed=discord.Embed(
                                title="rendering now",
                                description=f"rendering now {ovrd_msg}",
                                image="https://files.catbox.moe/6o59ey.gif",
                                color=0xDA70D6,
                            )
                        )
                    else:
                        await original_message.edit(
                            embed=discord.Embed(
                                title="render queue",
                                description=f"maimai queue, position #{position} {ovrd_msg}",
                                image="https://files.catbox.moe/6o59ey.gif",
                                color=0xDA70D6,
                            )
                        )
                    last_position = position
                    last_rendering_state = is_rendering
        await original_message.edit(f"```\n{simai_data[:1985]}\n```", file=discord.File(result, filename="render.mp4"), embed=None)
    except Exception as e:
        print(e)
        if active_job_id != job_id:
            try:
                queued_job_ids.remove(job_id)
            except ValueError:
                pass
        await original_message.edit("something errored", embed=None)
    await asyncio.sleep(2)
    await original_message.edit(embed=None)

@bot.slash_command(name="set_widget_link")
async def set_widget_link(ctx: discord.ApplicationContext):
    await ctx.respond("h-hi there... c-could you please click o-on [this link](https://discord.com/oauth2/authorize?client_id=1483249635102298162&response_type=token&scope=openid+sdk.social_layer) please?")

@bot.slash_command(name="set_widget_data")
async def set_widget_data(ctx: discord.ApplicationContext, pc: str, rating: str, applus: str, aps:str, sssplusranks: str, uname:str):
    dat = {
        "data": {
            "dynamic": [
                {"type": 1, "name": "playcount", "value": str(pc)},
                {"type": 1, "name": "rating", "value": str(rating)},
                {"type": 1, "name": "applus", "value": str(applus)},
                {"type": 1, "name": "aps", "value": str(aps)},
                {"type": 1, "name": "sssplusranks", "value": str(sssplusranks)},
                {"type": 1, "name": "uname", "value": str(uname)},
            ]
        }
    }
    auth_header = {"Authorization": f"Bot {os.getenv('TOKEN')}"}
    url = f"https://discord.com/api/v9/applications/1483249635102298162/users/{ctx.author.id}/identities/0/profile"
    await ctx.respond(f"widget data updated successfully?")
bot.run(os.getenv("TOKEN"))
