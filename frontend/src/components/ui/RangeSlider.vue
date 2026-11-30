<!-- frontend/src/components/ui/RangeSlider.vue -->
<!-- A native <input type="range"> drawn as Milō's slider: the browser drags
     and snaps; the component maps stops to values and hands the track one
     number, where the value sits from 0 to 1, which places the fill and the
     knob — so the two glide together from stop to stop. The browser's own
     thumb takes no pointer: the finger lands on the whole rail (on the knob
     alone when vertical) and moves the value by how far it travels, never to
     where it lands. -->
<template>
  <div :class="['slider-container', orientation, { disabled: disabled && !placeholder, placeholder, muted, stepped: isStepped, dragging: isHeld, labeled: hasLabel, glide, follow }]"
    :style="{ '--fraction': fraction }">
    <span v-if="hasLabel" class="slider-label text-body-medium">{{ label }}</span>

    <div ref="railRef" class="slider-rail" @pointerdown="startRailDrag" @pointermove="moveRailDrag">
      <div class="range-track"></div>

      <span
        v-for="index in tickIndexes"
        :key="index"
        class="range-tick"
        :class="{ 'range-tick--passed': index <= position }"
        :style="{ '--tick': index / (stops.length - 1) }"
      ></span>

      <input
        class="range-input"
        type="range"
        :min="posMin"
        :max="posMax"
        :step="isStepped ? 1 : step"
        :value="position"
        :disabled="disabled || placeholder"
        :aria-label="label || null"
        :aria-valuetext="currentLabel"
        @input="handleInput"
        @change="handleChange"
      />

      <span ref="knobRef" class="range-knob" aria-hidden="true"></span>
    </div>

    <!-- Beside the track, never on it: a thumb at either end covered it. -->
    <div v-if="orientation === 'horizontal' && !hideInlineValue" class="slider-value text-mono-medium"
      :class="{ 'slider-value--masked': showMuteGlyph || placeholder }">
      <template v-if="isStepped">
        <!-- Every label in one cell, all but the current one hidden: the box is as
             wide as the widest, so the track does not resize mid-drag. -->
        <span
          v-for="(stop, index) in stops"
          :key="stop.value"
          :class="{ 'slider-value__other': index !== position }"
        >{{ stop.label }}</span>
      </template>
      <template v-else>
        <!-- The widest reachable label, hidden, holds the box at its width for the same reason. -->
        <span class="slider-value__other">{{ widestLabel }}</span>
        <span>{{ valueLabel(effectiveValue) }}</span>
      </template>
      <Transition name="mute-fade">
        <SvgIcon v-if="showMuteGlyph" name="volumeOff" size="small" />
      </Transition>
    </div>
  </div>
</template>

<script setup>
import { computed, ref } from 'vue';
import { useI18n } from '@/services/i18n';
import { usePointerHold } from '@/composables/usePointerHold';
import { useTimer } from '@/composables/useTimer';
import { UNITS } from '@/utils/units';
import SvgIcon from '@/components/ui/SvgIcon.vue';

const props = defineProps({
  modelValue: { type: Number, required: true },
  min: { type: Number, default: 0 },
  max: { type: Number, default: 100 },
  step: { type: Number, default: 1 },
  orientation: { type: String, default: 'horizontal' },
  disabled: { type: Boolean, default: false },
  muted: { type: Boolean, default: false },
  // Written the way the UI language writes it (spacing, decimal comma); '' is a bare number.
  unit: { type: String, default: '', validator: (value) => value === '' || UNITS.includes(value) },
  hideInlineValue: { type: Boolean, default: false },
  // The setting's name, drawn on its own line above the track.
  label: { type: String, default: '' },
  // Discrete stops [{ value, label }], spread evenly along the track whatever
  // their values — log-spaced values give a log scale. Overrides min/max/step/
  // unit; the inline value shows the stop's label.
  steps: { type: Array, default: null },
  // A stop at every step from min to max, labeled like the continuous value:
  // for a setting chosen among a few levels rather than dialed in.
  ticks: { type: Boolean, default: false },
  // A value set from outside glides to its place instead of jumping: for a
  // value that moves in one go (an EQ preset), never one that streams in (a
  // volume under the encoder) — that is `follow`.
  glide: { type: Boolean, default: false },
  // A value that streams in from outside (a level the server echoes every
  // 50-80 ms, another slider's drag) eases to each new place quickly and
  // without a spring, each new value taking over from where the knob is
  // drawn, so a slider moved by something else slides rather than steps.
  follow: { type: Boolean, default: false },
  // No value to show yet (a record still on its way): the track alone, with no
  // fill, knob, passed stop or figure, so no position is asserted. Inert, but
  // not dimmed like `disabled` — it is the control's shape waiting for a value,
  // not a refusal, and a dimmed faint track all but disappears.
  placeholder: { type: Boolean, default: false }
});

const emit = defineEmits(['update:modelValue', 'input', 'change', 'drag-start', 'drag-end']);

const { held: isDragging, press } = usePointerHold({ onRelease: stopDrag });
const timer = useTimer();

// A horizontal rail takes the pointer, not the knob alone, and the value
// moves by how far the finger travels from where it landed — no jump to the
// touch point, nothing until it moves: a 28px knob is a small target on the
// kiosk's touch screen. A vertical rail leaves the page's scroll to the
// browser (the EQ's ten bands fill the modal's width, and a whole rail taking
// the finger would make them a band no scroll can cross): its knob alone,
// widened for the finger, takes the press. A touch on a rail waits a beat before showing the knob held: a finger
// starting to scroll the list is cancelled by the browser within it.
const TOUCH_HOLD_DELAY_MS = 120;
// A touch on the rail moves the value only once it has travelled this far,
// and further along the rail than across it: before that it may be a scroll
// the browser has not claimed yet, and a value set by it would be sent.
const TOUCH_SLOP_PX = 8;

const railRef = ref(null);
const knobRef = ref(null);
// The knob drawn held: once the press is an edit, or a touch has stayed.
const isHeld = ref(false);
let railDrag = null;
let holdTimer = null;

// A muted level still moves: the readout shows the mute glyph, and the level while dragged.
const showMuteGlyph = computed(() => props.muted && !isHeld.value);

// Local value during drag - prevents external updates (WebSocket echo) from causing jumps
const localDragValue = ref(null);
// The value a press started from: a press that ends where it started is no commit.
let dragStartValue = null;
// The value last committed, so the browser's own change after a drag is not
// sent a second time.
let lastCommitted = null;
// Arrow keys move the input with no pointer: each step is run as a drag of its
// own, so callers that commit on drag-end (a volume, an EQ band) commit it.
let keyboardEditing = false;

// Effective value: local during drag, prop otherwise
const effectiveValue = computed(() => {
  return localDragValue.value !== null ? localDragValue.value : props.modelValue;
});

const stops = computed(() => {
  if (props.steps?.length) return props.steps;
  if (!props.ticks) return [];
  const count = Math.round((props.max - props.min) / props.step);
  return Array.from({ length: count + 1 }, (_, i) => {
    const value = parseFloat((props.min + i * props.step).toFixed(decimals.value));
    return { value, label: valueLabel(value) };
  });
});
const isStepped = computed(() => stops.value.length > 0);
const hasLabel = computed(() => Boolean(props.label) && props.orientation === 'horizontal');

// A stored value off the grid shows on the nearest stop; it is not rewritten
// until the user moves the thumb.
function stepIndex(value) {
  let best = 0;
  stops.value.forEach((stop, index) => {
    if (Math.abs(stop.value - value) < Math.abs(stops.value[best].value - value)) best = index;
  });
  return best;
}

// Where the thumb sits: the value itself, or the stop's index when stepped.
const posMin = computed(() => (isStepped.value ? 0 : props.min));
const posMax = computed(() => (isStepped.value ? stops.value.length - 1 : props.max));
const position = computed(() => (isStepped.value ? stepIndex(effectiveValue.value) : effectiveValue.value));

// Where the value sits along the track, 0 to 1 — the one number the fill reads.
// A zero/negative range (min === max, e.g. a curve point pinned between
// adjacent neighbours) sits at 0 rather than at NaN.
const fraction = computed(() => {
  const range = posMax.value - posMin.value;
  return range > 0 ? clamp((position.value - posMin.value) / range, 0, 1) : 0;
});

// Every stop, ends included.
const tickIndexes = computed(() => {
  if (!isStepped.value) return [];
  return stops.value.map((_, i) => i);
});

const { formatNumber, formatUnit } = useI18n();

const decimals = computed(() => (String(props.step).split('.')[1] ?? '').length);

function valueLabel(value, options = { maximumFractionDigits: decimals.value }) {
  return props.unit ? formatUnit(value, props.unit, options) : formatNumber(value, options);
}

const currentLabel = computed(() => (isStepped.value
  ? stops.value[position.value]?.label
  : valueLabel(effectiveValue.value)));

// Mono digits: the longest of the two bounds, at the step's precision, is the widest label.
const widestLabel = computed(() => {
  const [low, high] = [props.min, props.max].map(bound => valueLabel(bound, { minimumFractionDigits: decimals.value }));
  return high.length > low.length ? high : low;
});

function clamp(value, min, max) {
  return Math.max(min, Math.min(max, value));
}

// The input's own value, as the value it stands for: a stop's value, or the
// number at the step's precision (a float step drifts in the last digits).
function valueOf(input) {
  const raw = Number(input.value);
  if (isStepped.value) return stops.value[Math.round(raw)].value;
  return clamp(parseFloat(raw.toFixed(decimals.value)), props.min, props.max);
}

// A press on the rail, or on a vertical one's knob. A mouse, or a finger on
// the knob, edits at once; a touch on the rail waits for the slop, which tells
// a drag along the rail from a scroll across it.
function startRailDrag(event) {
  const vertical = props.orientation === 'vertical';
  const onKnob = event.target === knobRef.value;
  if ((vertical && !onKnob) || props.disabled || props.placeholder || !press(event)) return;
  const rail = railRef.value.getBoundingClientRect();
  const knob = vertical ? knobRef.value.offsetHeight : knobRef.value.offsetWidth;
  // The knob's run: the rail less the knob and its 2px each side.
  const travel = Math.max(1, (vertical ? rail.height : rail.width) - knob - 4);
  railDrag = { x0: event.clientX, y0: event.clientY, start: position.value, travel, engaged: false, abandoned: false };
  event.currentTarget.setPointerCapture?.(event.pointerId);
  if (event.pointerType === 'touch' && !onKnob) {
    holdTimer = timer.setTimeout(() => { isHeld.value = isDragging.value && !railDrag?.abandoned; }, TOUCH_HOLD_DELAY_MS);
  } else {
    engageRail(event);
  }
}

// The press becomes an edit, from the value as it stands now: no jump.
function engageRail(event) {
  railDrag.engaged = true;
  railDrag.x0 = event.clientX;
  railDrag.y0 = event.clientY;
  railDrag.start = position.value;
  isHeld.value = true;
  localDragValue.value = props.modelValue;
  dragStartValue = props.modelValue;
  lastCommitted = null;
  emit('drag-start');
}

function moveRailDrag(event) {
  if (!railDrag || railDrag.abandoned || !isDragging.value || props.disabled) return;
  const vertical = props.orientation === 'vertical';
  // Along the rail, in the direction the value grows (up, on a vertical one).
  const along = () => (vertical ? railDrag.y0 - event.clientY : event.clientX - railDrag.x0);
  if (!railDrag.engaged) {
    const across = Math.abs(vertical ? event.clientX - railDrag.x0 : event.clientY - railDrag.y0);
    if (Math.max(Math.abs(along()), across) < TOUCH_SLOP_PX) return;
    if (across >= Math.abs(along())) {
      railDrag.abandoned = true;
      isHeld.value = false;
      return;
    }
    engageRail(event);
  }
  const raw = clamp(railDrag.start + (along() / railDrag.travel) * (posMax.value - posMin.value), posMin.value, posMax.value);
  const value = isStepped.value
    ? stops.value[Math.round(raw)].value
    : clamp(parseFloat((props.min + Math.round((raw - props.min) / props.step) * props.step).toFixed(decimals.value)), props.min, props.max);
  if (value === effectiveValue.value) return;
  localDragValue.value = value;
  emit('update:modelValue', value);
  emit('input', value);
}

function handleInput(event) {
  const value = valueOf(event.target);
  if (value === effectiveValue.value) return;
  if (isDragging.value) {
    localDragValue.value = value;
  } else if (!keyboardEditing) {
    keyboardEditing = true;
    lastCommitted = null;
    emit('drag-start');
  }
  emit('update:modelValue', value);
  emit('input', value);
}

// The commit of a drag is sent here, on release, with the value dragged to:
// by the time the browser fires its own change, a caller that binds the value
// without v-model has not seen it, and the input has been put back.
function stopDrag() {
  const engaged = railDrag?.engaged;
  if (holdTimer !== null) timer.clear(holdTimer);
  holdTimer = null;
  railDrag = null;
  isHeld.value = false;
  // A touch that never became an edit (a tap, a scroll) started none.
  if (!engaged) return;
  const value = effectiveValue.value;
  if (value !== dragStartValue) {
    lastCommitted = value;
    emit('change', value);
  }
  emit('drag-end');
  localDragValue.value = null;
}

// The browser's change: after a key step, the commit; after a drag, the one
// already sent on release, skipped.
function handleChange(event) {
  const value = valueOf(event.target);
  if (value !== lastCommitted) {
    lastCommitted = value;
    emit('change', value);
  }
  if (keyboardEditing) {
    keyboardEditing = false;
    emit('drag-end');
  }
}
</script>

<style>
@property --slider-accent {
  syntax: '<color>';
  inherits: true;
  initial-value: transparent;
}

@property --fraction {
  syntax: '<number>';
  inherits: true;
  initial-value: 0;
}

/* How far the knob is held, 0 at rest to 1 held: it drives the knob's widening
   and the fill's following it, on one spring. */
@property --grow {
  syntax: '<number>';
  inherits: true;
  initial-value: 0;
}
</style>

<style scoped>
/* The Toggle's dimensions: a 32px track with its 46x28 pill knob inside it,
   2px from every side. The track and its fill are drawn by the component; the
   native input lies over them, 2px in from each end, so its thumb travels
   exactly where the knob belongs. While held, the knob widens by 4px, anchored
   where it stands — at the left end it grows to the right, at the right end to
   the left, in between in proportion — so it never eats into the track's ends,
   and the fill follows its right edge out to keep the 2px around it. */
.slider-container {
  --slider-accent: var(--color-text-secondary);
  --track-thickness: var(--rail-height);
  --knob-width: 46px;
  --knob-height: 28px;
  /* The 4px the knob widens by, as a share of its width (a length cannot
     divide a length in every engine yet). */
  --knob-grow: 0.087;
  /* The knob plus its 2px each side: the length of track it stands on. */
  --thumb-length: calc(var(--knob-width) + 4px);
  --grow: 0;
  /* What the knob's right edge moves out by: none at the right end. */
  --fill-extra: calc(var(--grow) * 4px * (1 - var(--fraction)));
  transition: --slider-accent var(--transition-fast), --grow var(--transition-spring-light), opacity var(--transition-fast);
  display: flex;
  gap: var(--space-02);
}

.slider-container.dragging {
  --slider-accent: var(--color-brand);
  --grow: 1;
}

/* The fill and the knob both read --fraction, so they move as one. While a
   continuous slider is dragged it follows the finger untransitioned; between
   stops it glides, quickly and without a spring, so a fast sweep does not
   bounce at each stop. A value changed elsewhere is not eased unless the
   caller asks (`glide`): a drag starts from the value, not from where the
   knob is drawn, and a knob still on its way would move off its path — a fair price
   for a whole curve moving in one go. A level that streams in asks for `follow`
   instead: a 200ms ease, short enough that a press landing mid-way barely moves.
   A press drops --fraction from the list, which cancels a glide in flight. */

.slider-container.stepped.dragging {
  transition: --slider-accent var(--transition-fast), --fraction 120ms var(--easeOutCubic), --grow var(--transition-spring-light);
}

/* The base list restated: `transition` replaces it whole. */
.slider-container.glide:not(.dragging) {
  transition: --slider-accent var(--transition-fast), --fraction var(--transition-spring-soft), --grow var(--transition-spring-light), opacity var(--transition-fast);
}

/* Short and monotone: a spring restarted by every echo would wobble, and a
   longer ease would trail the stream. */
.slider-container.follow:not(.dragging) {
  transition: --slider-accent var(--transition-fast), --fraction var(--transition-fast), --grow var(--transition-spring-light), opacity var(--transition-fast);
}

.slider-rail {
  position: relative;
  flex: 1;
  min-width: 0;
}

.slider-container.horizontal {
  width: 100%;
  height: var(--rail-height);
}

.slider-container.vertical {
  width: var(--rail-height);
  flex: 1;
  flex-direction: column;
}

.slider-container.vertical .slider-rail {
  min-height: 260px;
}

/* === TRACK AND FILL === */
.range-track {
  position: absolute;
  border-radius: var(--radius-full);
  background: var(--color-fill-faint);
  /* The fill's extra run past a held knob never pokes out of the track's
     rounded end, at the maximum or on the spring's overshoot. */
  overflow: hidden;
  pointer-events: none;
}

/* The fill is a pill of its own, running to the knob's far edge so the knob
   always sits on it and its rounded end wraps the knob's. */
.range-track::before {
  content: '';
  position: absolute;
  border-radius: inherit;
  background: var(--slider-accent);
}

.horizontal .range-track {
  left: 0;
  right: 0;
  top: 50%;
  height: var(--track-thickness);
  transform: translateY(-50%);
}

.horizontal .range-track::before {
  top: 0;
  bottom: 0;
  left: 0;
  width: calc(var(--thumb-length) + var(--fraction) * (100% - var(--thumb-length)) + var(--fill-extra));
}

.vertical .range-track {
  top: 0;
  bottom: 0;
  left: 50%;
  width: var(--track-thickness);
  transform: translateX(-50%);
}

.vertical .range-track::before {
  left: 0;
  right: 0;
  bottom: 0;
  height: calc(var(--thumb-length) + var(--fraction) * (100% - var(--thumb-length)) + var(--fill-extra));
}

/* === THE NATIVE INPUT === */
/* The input takes no pointer, its thumb neither: the rail does (below). It
   stays for the keys, the focus and what a screen reader announces. */
.range-input {
  position: absolute;
  margin: 0;
  padding: 0;
  -webkit-appearance: none;
  appearance: none;
  background: transparent;
  pointer-events: none;
  touch-action: none;
  outline: none;
}

.horizontal .range-input {
  left: 2px;
  top: 50%;
  width: calc(100% - 4px);
  height: var(--knob-height);
  transform: translateY(-50%);
}

/* Bottom to top, as a fader is read. */
.vertical .range-input {
  top: 2px;
  left: 50%;
  width: var(--knob-height);
  height: calc(100% - 4px);
  transform: translateX(-50%);
  writing-mode: vertical-lr;
  direction: rtl;
}

.range-input::-webkit-slider-runnable-track {
  height: 100%;
  background: transparent;
  border: none;
}

.range-input::-moz-range-track {
  height: 100%;
  background: transparent;
  border: none;
}

/* Invisible but there: it takes the pointer, and a thumb at opacity 0 still
   does. Safari draws its own shadow under a thumb with no appearance, so the
   shadow and the border go too, not only the fill. */
.range-input::-webkit-slider-thumb {
  -webkit-appearance: none;
  appearance: none;
  width: var(--knob-width);
  height: var(--knob-height);
  border: none;
  border-radius: var(--radius-full);
  background: transparent;
  box-shadow: none;
  opacity: 0;
  pointer-events: none;
}

.range-input::-moz-range-thumb {
  width: var(--knob-width);
  height: var(--knob-height);
  border: none;
  border-radius: var(--radius-full);
  background: transparent;
  box-shadow: none;
  opacity: 0;
  pointer-events: none;
}

/* A fader cap across a vertical track: wider than tall, as horizontally. */
.vertical .range-input::-webkit-slider-thumb {
  width: var(--knob-height);
  height: var(--knob-width);
}

.vertical .range-input::-moz-range-thumb {
  width: var(--knob-height);
  height: var(--knob-width);
}


/* A horizontal rail takes the pointer, the thumb none: the finger lands
   anywhere on it, and scrolling across it stays the browser's. It reaches
   12px above and below what is drawn, so a finger that lands a little off
   the 32px rail still grabs it — the multiroom rows sit 24px apart, so two
   rails meet at the line between them and never overlap. A vertical one
   takes it on its knob only, 8px wider all round than drawn, and the page
   scrolls over the rest. */
.slider-rail {
  user-select: none;
  -webkit-tap-highlight-color: transparent;
}

.horizontal .slider-rail {
  touch-action: pan-y;
  cursor: grab;
}

.horizontal .slider-rail::before {
  content: '';
  position: absolute;
  inset: -12px 0;
}

.vertical .range-knob {
  pointer-events: auto;
  touch-action: none;
  cursor: grab;
}

.vertical .range-knob::before {
  content: '';
  position: absolute;
  inset: -8px;
}

.horizontal.dragging .slider-rail,
.vertical.dragging .range-knob {
  cursor: grabbing;
}

.horizontal.disabled .slider-rail,
.vertical.disabled .range-knob {
  cursor: not-allowed;
}

.horizontal.placeholder .slider-rail,
.vertical.placeholder .range-knob {
  cursor: default;
}

/* === KNOB === */
/* The knob seen: the native thumb under it is transparent and only takes the
   pointer, since a native thumb jumps from stop to stop and cannot glide. It
   stands where the thumb does, by the fill's own formula. Held, it widens by
   4px from where it stands along the track (its own fraction across it), so
   the end it is near stays put. */
.range-knob {
  position: absolute;
  border-radius: var(--radius-full);
  background: var(--color-thumb);
  box-shadow: var(--shadow-knob);
  pointer-events: none;
}

.horizontal .range-knob {
  top: 50%;
  left: calc(2px + var(--fraction) * (100% - var(--thumb-length)));
  width: var(--knob-width);
  height: var(--knob-height);
  transform: translateY(-50%) scaleX(calc(1 + var(--grow) * var(--knob-grow)));
  transform-origin: calc(var(--fraction) * 100%) 50%;
}

.vertical .range-knob {
  left: 50%;
  bottom: calc(2px + var(--fraction) * (100% - var(--thumb-length)));
  width: var(--knob-height);
  height: var(--knob-width);
  transform: translateX(-50%) scaleY(calc(1 + var(--grow) * var(--knob-grow)));
  transform-origin: 50% calc((1 - var(--fraction)) * 100%);
}

.range-input:focus-visible ~ .range-knob {
  box-shadow: var(--shadow-knob), 0 0 0 2px var(--color-brand);
}

/* === STOPS === */
/* The stops sit under the track, never on it: the ones the value has passed
   a light gray, the ones ahead barely there. Placed by the thumb's own formula. */
.range-tick {
  position: absolute;
  width: 3px;
  height: 3px;
  border-radius: var(--radius-full);
  background: var(--color-fill-soft);
  pointer-events: none;
  transition: background-color var(--transition-fast);
}

.range-tick--passed {
  background: var(--color-text-tertiary);
}

.slider-container.horizontal.stepped {
  margin-bottom: var(--space-03);
}

.horizontal .range-tick {
  left: calc(var(--thumb-length) / 2 + var(--tick) * (100% - var(--thumb-length)));
  top: calc(50% + var(--track-thickness) / 2 + 7px);
  transform: translate(-50%, -50%);
}

.vertical .range-tick {
  bottom: calc(var(--thumb-length) / 2 + var(--tick) * (100% - var(--thumb-length)));
  left: calc(50% + var(--track-thickness) / 2 + 7px);
  transform: translate(-50%, 50%);
}

/* === STATES === */
.slider-container.disabled {
  opacity: var(--opacity-disabled);
}

/* The value fades in where it lands rather than popping on the empty track. */
.range-track::before,
.range-knob {
  transition: opacity var(--transition-fast);
}

.slider-container.placeholder .range-track::before,
.slider-container.placeholder .range-knob {
  opacity: 0;
}

.slider-container.placeholder .range-tick--passed {
  background: var(--color-fill-soft);
}

/* Muted is not disabled: the level still moves, nothing sounds. The fill
   drops to the unpassed ticks' tone — and never the brand while dragged,
   since what is set is not heard. */
.slider-container.muted,
.slider-container.muted.dragging {
  --slider-accent: var(--color-fill-soft);
}

.slider-container.muted .slider-value {
  color: var(--color-text-secondary);
}

/* === VALUE === */
/* One width for every slider's value, so the tracks of a section line up and
   none resizes mid-drag; a label longer than that (a long translation) widens
   it, the widest label held hidden in the same cell. */
.slider-value {
  display: grid;
  place-items: center;
  flex-shrink: 0;
  min-width: 88px;
  padding: 0 var(--space-03);
  border-radius: var(--radius-full);
  background: var(--color-fill-faint);
  color: var(--slider-accent);
  white-space: nowrap;
}

.slider-value > * {
  grid-area: 1 / 1;
}

/* The level and the mute glyph take turns in the one cell, never both at
   once: what leaves fades out, then what comes fades in, delayed by the
   leave. The two halves together last the 200ms the track's and the
   Toggle's colors take (--transition-fast), so the swap ends with them. */
.slider-value {
  --swap-half: 100ms;
}

.slider-value > span {
  transition: opacity var(--swap-half) var(--easeOutCubic) var(--swap-half);
}

.slider-value__other {
  visibility: hidden;
}

.slider-value--masked > span {
  opacity: 0;
  transition: opacity var(--swap-half) var(--easeInCubic);
}

/* The glyph keeps the muted ink through its leave: on unmute the cell's
   color falls back to --slider-accent, still on its way up from the muted
   fill, and the fading glyph would drop to that tone and climb back. */
.slider-value > .icon {
  color: var(--color-text-secondary);
}

.mute-fade-enter-active {
  transition: opacity var(--swap-half) var(--easeOutCubic) var(--swap-half);
}

.mute-fade-leave-active {
  transition: opacity var(--swap-half) var(--easeInCubic);
}

.mute-fade-enter-from,
.mute-fade-leave-to {
  opacity: 0;
}

/* With a label: the name on its own line above the track, the value in its
   pill beside the track as without one. */
.slider-container.horizontal.labeled {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  grid-template-areas:
    "label label"
    "rail value";
  gap: var(--space-03) var(--space-02);
  height: auto;
}

.slider-label {
  grid-area: label;
  min-width: 0;
  color: var(--color-text-secondary);
}

.labeled .slider-rail {
  grid-area: rail;
  height: var(--rail-height);
}

.labeled .slider-value {
  grid-area: value;
}

@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .slider-container {
    --knob-width: 40px;
    --knob-height: 24px;
    --knob-grow: 0.1;
  }
}
</style>
