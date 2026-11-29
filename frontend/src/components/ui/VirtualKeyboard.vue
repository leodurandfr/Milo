<!-- frontend/src/components/ui/VirtualKeyboard.vue -->
<template>
  <div>
    <Transition name="keyboard">
      <div v-if="isKeyboardVisible && shouldShowKeyboard" ref="keyboardRef" class="virtual-keyboard glass-shell">

        <!-- What the field suggests completing its value into, above its
             display (the search's completions): a pick is the value, and is
             submitted. The row grows the keyboard only while it has some. -->
        <Transition name="keyboard-suggestions">
          <div v-if="shownSuggestions.length" class="keyboard-suggestions">
            <button v-for="text in shownSuggestions" :key="text" v-press type="button"
              class="keyboard-suggestion text-body-medium" @pointerdown.prevent
              @click="handleSuggestion(text)">
              <span class="keyboard-suggestion-text">{{ text }}</span>
            </button>
          </div>
        </Transition>

        <!-- Header: Input display + Backspace -->
        <div class="keyboard-header">
          <div class="keyboard-input-display" :class="{ 'has-reveal': isSecret }">
            <input ref="displayInput" :type="isMasked ? 'password' : 'text'" v-model="keyboardValue"
              :placeholder="keyboardPlaceholder" :autocomplete="isSecret ? 'new-password' : undefined"
              class="keyboard-display-input heading-3" inputmode="none" />
            <!-- The field's own eye may sit under the keyboard: this one is
                 always in reach, and both drive the same state. -->
            <IconButton v-if="isSecret" class="keyboard-reveal" variant="ghost" size="small"
              :icon="isMasked ? 'eye' : 'eyeSlash'"
              :aria-label="isMasked ? t('common.showPassword') : t('common.hidePassword')"
              @pointerdown.prevent @click="keyboardState.toggleRevealed()" />
          </div>
          <button class="keyboard-key key-backspace"
            @pointerdown.prevent="startBackspaceRepeat"
            @pointerup.prevent="stopBackspaceRepeat"
            @pointerleave="stopBackspaceRepeat"
            @pointercancel="stopBackspaceRepeat">
            <SvgIcon name="keyboardDelete" :size="24" />
          </button>
        </div>

        <div class="keyboard-keys">
          <!-- Row 1: 10 character keys -->
          <div class="keyboard-row">
            <button v-for="key in currentRow1" :key="'r1-' + key"
              class="keyboard-key text-body-medium"
              @pointerdown.prevent="onKeyPointerDown($event, key)"
              @pointerup.prevent="onKeyPointerUp($event)"
              @pointerleave="onKeyPointerLeave"
              @pointercancel="onKeyPointerCancel">
              {{ key }}
            </button>
          </div>

          <!-- Row 2: 10 character keys -->
          <div class="keyboard-row">
            <button v-for="key in currentRow2" :key="'r2-' + key"
              class="keyboard-key text-body-medium"
              @pointerdown.prevent="onKeyPointerDown($event, key)"
              @pointerup.prevent="onKeyPointerUp($event)"
              @pointerleave="onKeyPointerLeave"
              @pointercancel="onKeyPointerCancel">
              {{ key }}
            </button>
          </div>

          <!-- Row 3: [caps/#+=/123] + character keys + [submit →] -->
          <div class="keyboard-row">
            <button class="keyboard-key key-caps"
              :class="{ 'caps-active': isCapsLock && keyboardMode === 'abc' }"
              @pointerdown.prevent
              @click="handleRow3Left">
              <template v-if="keyboardMode === 'abc'">
                <SvgIcon :name="isCapsLock ? 'keyboardCapsLockFilled' : 'keyboardCapsLock'" :size="24" />
              </template>
              <template v-else-if="keyboardMode === 'numbers'"><span class="text-body-medium">#+=</span></template>
              <template v-else><span class="text-body-medium">123</span></template>
            </button>

            <button v-for="key in currentRow3" :key="'r3-' + key"
              class="keyboard-key text-body-medium"
              @pointerdown.prevent="onKeyPointerDown($event, key)"
              @pointerup.prevent="onKeyPointerUp($event)"
              @pointerleave="onKeyPointerLeave"
              @pointercancel="onKeyPointerCancel">
              {{ key }}
            </button>

            <button class="keyboard-key key-enter"
              @pointerdown.prevent
              @click="handleSubmit">
              <SvgIcon name="keyboardEnter" :size="24" />
            </button>
          </div>

          <!-- Row 4: [shift] + [mode toggle] + [space] + [dismiss ⌨] -->
          <div class="keyboard-row">
            <button class="keyboard-key key-shift"
              :class="{ 'shift-active': isShiftHeld }"
              @pointerdown.prevent
              @click="toggleShift">
              <SvgIcon name="keyboardShift" :size="24" />
            </button>
            <button class="keyboard-key key-mode text-body-medium"
              :class="{ 'mode-active': keyboardMode !== 'abc' }"
              @pointerdown.prevent
              @click="toggleMode">
              {{ modeToggleLabel }}
            </button>
            <button class="keyboard-key key-space"
              @pointerdown.prevent
              @click="addChar(' ')">
            </button>
            <button class="keyboard-key key-dot text-body-medium"
              @pointerdown.prevent="onKeyPointerDown($event, '.')"
              @pointerup.prevent="onKeyPointerUp($event)"
              @pointerleave="onKeyPointerLeave"
              @pointercancel="onKeyPointerCancel">
              .
            </button>
            <button class="keyboard-key key-dismiss"
              @pointerdown.prevent
              @click="handleClose">
              <SvgIcon name="keyboardHide" :size="24" />
            </button>
          </div>
        </div>

        <!-- Key press popup (shows enlarged character above pressed key) -->
        <div v-if="pressPopup.visible" class="key-press-popup heading-2"
          :style="pressPopup.style">
          {{ pressPopup.char }}
        </div>

        <!-- Long press accent popup (shows row of accent variants) -->
        <div v-if="accentPopup.visible" class="accent-popup"
          :style="accentPopup.style">
          <div v-for="(accent, i) in accentPopup.variants" :key="accent"
            class="accent-option text-body-medium"
            :class="{ 'accent-selected': accentPopup.selectedIndex === i }">
            {{ accent }}
          </div>
        </div>

      </div>
    </Transition>
  </div>
</template>

<script setup>
import { ref, reactive, computed, nextTick, onUnmounted, watch } from 'vue';
import { useI18n } from '@/services/i18n';
import { useVirtualKeyboard, useKeyboardAvailability } from '@/composables/useVirtualKeyboard';
import { useTimer } from '@/composables/useTimer';
import SvgIcon from '@/components/ui/SvgIcon.vue';
import IconButton from '@/components/ui/IconButton.vue';
import { keyLayout, accentVariants } from './keyboard/layouts';
import { pressPopupPlacement, accentPopupPlacement, accentIndexAt } from './keyboard/geometry';
import { useScreenInset } from '@/composables/useScreenInset';

const { t, getCurrentLanguage } = useI18n();
const timer = useTimer();
const keyboardState = useVirtualKeyboard();
const { shouldShowKeyboard } = useKeyboardAvailability();
const { insetPx } = useScreenInset();

const keyboardRef = ref(null);
const displayInput = ref(null);

const isKeyboardVisible = computed(() => keyboardState.isVisible.value);
const keyboardValue = computed({
  get: () => keyboardState.currentValue.value,
  set: (val) => keyboardState.updateValue(val)
});
const keyboardPlaceholder = computed(() => keyboardState.placeholder.value);
const isSecret = computed(() => keyboardState.secret.value);
const isMasked = computed(() => isSecret.value && !keyboardState.revealed.value?.value);
// At most three, side by side, as a phone's keyboard shows them.
const MAX_SUGGESTIONS = 3;
const shownSuggestions = computed(() => (keyboardState.suggestions.value ?? []).slice(0, MAX_SUGGESTIONS));

// Keyboard internal state
const keyboardMode = ref('abc'); // 'abc', 'numbers', 'symbols'
const isCapsLock = ref(false);
const isShiftHeld = ref(false);
const isUppercase = computed(() => isCapsLock.value || isShiftHeld.value);

// ===== COMPUTED: layout selection =====
const accentMap = computed(() => accentVariants(getCurrentLanguage()));
const currentModeLayout = computed(() => keyLayout(getCurrentLanguage())[keyboardMode.value]);

const transformKey = (key) => {
  if (keyboardMode.value === 'abc' && isUppercase.value) return key.toUpperCase();
  return key;
};

const currentRow1 = computed(() => currentModeLayout.value.row1.map(transformKey));
const currentRow2 = computed(() => currentModeLayout.value.row2.map(transformKey));
const currentRow3 = computed(() => currentModeLayout.value.row3.map(transformKey));

const modeToggleLabel = computed(() => {
  if (keyboardMode.value === 'abc') return '?123';
  return 'ABC';
});

// ===== POPUP STATE =====
const pressPopup = reactive({ visible: false, char: '', style: {} });
const accentPopup = reactive({ visible: false, variants: [], selectedIndex: -1, style: {} });
const LONG_PRESS_DURATION = 500;

// ===== BACKSPACE REPEAT STATE =====
let backspaceInterval = null;

// ===== CORE FUNCTIONS =====
function addChar(char) {
  keyboardValue.value += char;
  if (isShiftHeld.value) isShiftHeld.value = false;
  focusDisplayInput();
}

function backspace() {
  keyboardValue.value = keyboardValue.value.slice(0, -1);
  focusDisplayInput();
}

function toggleCapsLock() {
  isCapsLock.value = !isCapsLock.value;
}

function toggleShift() {
  isShiftHeld.value = !isShiftHeld.value;
}

// Row 3 left: Caps Lock in abc mode, #+=  toggle in numbers/symbols
function handleRow3Left() {
  if (keyboardMode.value === 'abc') {
    toggleCapsLock();
  } else if (keyboardMode.value === 'numbers') {
    keyboardMode.value = 'symbols';
  } else {
    keyboardMode.value = 'numbers';
  }
}

// Row 4 mode: .?123 / ABC toggle between abc and numbers
function toggleMode() {
  if (keyboardMode.value === 'abc') {
    keyboardMode.value = 'numbers';
  } else {
    keyboardMode.value = 'abc';
  }
}

function resetState() {
  keyboardMode.value = 'abc';
  isCapsLock.value = false;
  isShiftHeld.value = false;
  releaseAllPresses();
}

function handleSubmit() {
  keyboardState.submit();
  resetState();
}

function handleClose() {
  keyboardState.close();
  resetState();
}

// A suggestion submits the field, as the enter key does, and like it leaves
// the next field a keyboard in its first mode.
function handleSuggestion(text) {
  keyboardState.pickSuggestion(text);
  resetState();
}

// ===== KEY PRESS POPUP =====
function showPressPopup(keyEl, key) {
  // An enlarged echo of each key would spell out a masked value
  if (isMasked.value || !keyboardRef.value) return;

  const { left, bottom, width } = pressPopupPlacement(
    keyEl.getBoundingClientRect(),
    keyboardRef.value.getBoundingClientRect()
  );

  pressPopup.char = key;
  pressPopup.style = {
    left: `${left}px`,
    bottom: `${bottom}px`,
    width: `${width}px`
  };
  pressPopup.visible = true;
}

// ===== ACCENT POPUP =====
function showAccentPopup(keyEl, key) {
  const variants = accentMap.value[key.toLowerCase()];
  if (!variants || variants.length === 0 || !keyboardRef.value) return false;

  const mappedVariants = isUppercase.value
    ? variants.map(v => v.toUpperCase())
    : [...variants];

  const { left, bottom } = accentPopupPlacement(
    keyEl.getBoundingClientRect(),
    keyboardRef.value.getBoundingClientRect(),
    mappedVariants.length,
    insetPx.value
  );

  accentPopup.variants = mappedVariants;
  accentPopup.selectedIndex = -1;
  accentPopup.style = {
    left: `${left}px`,
    bottom: `${bottom}px`
  };
  accentPopup.visible = true;
  pressPopup.visible = false;
  return true;
}

// ===== POINTER EVENT HANDLERS =====
// One press per finger, keyed by pointerId: the kiosk's screen is multi-touch,
// and a second finger landing before the first lifts is ordinary fast typing.
// Each press keeps the key it went down on and its own long-press timer, so a
// finger types its own key when it lifts, and a timer is never orphaned by the
// next press. The accent popup belongs to the one finger whose long press
// opened it; the others go on typing their keys.
//
// A long press is what the finger did, read off the events' own timestamps,
// not what the timer saw: on a busy Pi (a search rendering its results) input
// reaches the page several hundred ms late, so a 60 ms tap's pointerup was
// measured arriving ~600 ms after its pointerdown was handled — after the
// timer had opened the accent popup, which then took the release and typed
// nothing (in French every vowel, c and y have accents). The timer still
// opens the popup; a release that was a tap closes it and types the key.
const presses = new Map(); // pointerId → { key, el, longPressTimer, downAt }
let accentOwner = null; // pointerId of the finger the accent popup follows
let pressPopupOwner = null; // pointerId of the finger the press popup echoes

function clearLongPress(press) {
  if (press?.longPressTimer) {
    timer.clear(press.longPressTimer);
    press.longPressTimer = null;
  }
}

function releasePress(pointerId) {
  clearLongPress(presses.get(pointerId));
  presses.delete(pointerId);
  if (pressPopupOwner === pointerId) {
    pressPopup.visible = false;
    pressPopupOwner = null;
  }
}

function releaseAllPresses() {
  [...presses.keys()].forEach(releasePress);
  pressPopup.visible = false;
  pressPopupOwner = null;
  cleanupAccentListeners();
  stopBackspaceRepeat();
}

function onKeyPointerDown(event, key) {
  const pointerId = event.pointerId;
  // A pointer id comes back (the mouse's is always the same): a press it
  // left without a release on a key is dropped, not typed — and so is the
  // accent popup it may still hold.
  if (pointerId === accentOwner) cleanupAccentListeners();
  releasePress(pointerId);
  const press = { key, el: event.currentTarget, longPressTimer: null, downAt: event.timeStamp };
  presses.set(pointerId, press);
  pressPopupOwner = pointerId;
  showPressPopup(press.el, key);

  if (accentMap.value[key.toLowerCase()]) {
    press.longPressTimer = timer.setTimeout(() => {
      press.longPressTimer = null;
      // One accent popup at a time: another finger already holds it.
      if (accentPopup.visible) return;
      if (!showAccentPopup(press.el, press.key)) return;
      accentOwner = pointerId;
      pressPopupOwner = null; // showAccentPopup hid the echo, whoever's it was
      // Once accent popup is shown, listen on document for slide-to-select
      document.addEventListener('pointermove', onDocumentPointerMove);
      document.addEventListener('pointerup', onDocumentPointerUp);
      document.addEventListener('pointercancel', onDocumentPointerUp);
    }, LONG_PRESS_DURATION);
  }
}

function onKeyPointerUp(event) {
  const pointerId = event.pointerId;
  // Only a press that went down on a key and was not dropped since (a
  // cancel, the window losing focus) types.
  const press = presses.get(pointerId);

  if (pointerId === accentOwner) {
    // The finger the accent popup follows: the document-level handler picks
    // the accent it slid to — unless the finger lifted before a long press,
    // and only the late delivery of its release let the timer open the popup.
    // Closing it here removes that handler before the event reaches it.
    if (!press || event.timeStamp - press.downAt >= LONG_PRESS_DURATION) return;
    cleanupAccentListeners();
  }

  if (!press) return;
  releasePress(pointerId);
  addChar(press.key);
}

function onKeyPointerLeave(event) {
  // Don't cancel if accent popup is active (finger sliding to popup)
  if (event.pointerId === accentOwner) return;

  // The press stays, so the key it went down on is still the one typed
  // where it is released; only its long press and its echo end.
  clearLongPress(presses.get(event.pointerId));
  if (pressPopupOwner === event.pointerId) {
    pressPopup.visible = false;
    pressPopupOwner = null;
  }
}

// A press the browser took back (a gesture, the window losing the pointer)
// types nothing.
function onKeyPointerCancel(event) {
  if (event.pointerId === accentOwner) return;
  releasePress(event.pointerId);
}

function onDocumentPointerMove(event) {
  if (!accentPopup.visible || !keyboardRef.value) return;
  if (event.pointerId !== accentOwner) return;

  accentPopup.selectedIndex = accentIndexAt(
    event.clientX,
    keyboardRef.value.getBoundingClientRect().left,
    parseFloat(accentPopup.style.left),
    accentPopup.variants.length
  );
}

function onDocumentPointerUp(event) {
  if (!accentPopup.visible || event.pointerId !== accentOwner) return;

  // Only insert if user has slid to an accent (selectedIndex >= 0), and
  // never on a cancel
  if (event.type === 'pointerup' && accentPopup.selectedIndex >= 0) {
    const selected = accentPopup.variants[accentPopup.selectedIndex];
    if (selected) addChar(selected);
  }
  cleanupAccentListeners();
  releasePress(event.pointerId);
}

function cleanupAccentListeners() {
  accentPopup.visible = false;
  accentOwner = null;
  document.removeEventListener('pointermove', onDocumentPointerMove);
  document.removeEventListener('pointerup', onDocumentPointerUp);
  document.removeEventListener('pointercancel', onDocumentPointerUp);
}

// ===== BACKSPACE REPEAT =====
// One repeat at a time, stopped by the release, a cancel, the window losing
// focus, or the keyboard going away: the component is mounted once for the
// app's life, so a repeat nothing stops would erase every field opened next.
function startBackspaceRepeat() {
  stopBackspaceRepeat();
  backspace();
  backspaceInterval = timer.setInterval(backspace, 100);
}

function stopBackspaceRepeat() {
  if (backspaceInterval) {
    timer.clear(backspaceInterval);
    backspaceInterval = null;
  }
}

// ===== OUTSIDE CLICK HANDLER =====
function handleOutsideClick(event) {
  if (keyboardRef.value && keyboardRef.value.contains(event.target)) return;
  if (event.target.closest('.input-container')) return;
  handleClose();
}

// ===== ORIGIN ELEMENT VISIBILITY CHECK =====
// Detects when the element that opened the keyboard becomes hidden
// (e.g. parent modal closing with opacity animation, component removed from DOM)
let originCheckInterval = null;

function isAncestorHidden(el) {
  let current = el;
  while (current && current !== document.documentElement) {
    const opacity = parseFloat(getComputedStyle(current).opacity);
    if (opacity < 0.1) return true;
    current = current.parentElement;
  }
  return false;
}

// A field still mounted but no longer drawn: a navigation the full player
// covers is kept mounted and skipped by `content-visibility: hidden`
// (useCover), which no opacity reads — the auto player opening over a search
// left the keyboard over the player, typing into a field nobody could see.
function isNotDrawn(el) {
  return el.checkVisibility?.({ visibilityProperty: true }) === false;
}

function startOriginCheck() {
  stopOriginCheck();
  originCheckInterval = timer.setInterval(() => {
    const el = keyboardState.originElement.value;
    if (!el) return;
    if (!el.isConnected || isAncestorHidden(el) || isNotDrawn(el)) {
      handleClose();
    }
  }, 200);
}

function stopOriginCheck() {
  if (originCheckInterval) {
    timer.clear(originCheckInterval);
    originCheckInterval = null;
  }
}

function focusDisplayInput() {
  nextTick(() => {
    if (displayInput.value) {
      displayInput.value.focus({ preventScroll: true });
      const len = displayInput.value.value.length;
      displayInput.value.setSelectionRange(len, len);
    }
  });
}

watch(isKeyboardVisible, (visible) => {
  if (visible) {
    startOriginCheck();
    focusDisplayInput();
    window.addEventListener('blur', releaseAllPresses);
    timer.setTimeout(() => {
      document.addEventListener('pointerdown', handleOutsideClick);
    }, 0);
  } else {
    stopOriginCheck();
    window.removeEventListener('blur', releaseAllPresses);
    document.removeEventListener('pointerdown', handleOutsideClick);
    // Closed from outside (the field unmounted, a modal closing) as well as
    // by its own keys: no press, repeat or popup outlives the keyboard.
    resetState();
  }
});

onUnmounted(() => {
  stopOriginCheck();
  window.removeEventListener('blur', releaseAllPresses);
  document.removeEventListener('pointerdown', handleOutsideClick);
  cleanupAccentListeners();
  // Long-press timers / backspaceInterval are auto-cleared by useTimer.
});
</script>

<style scoped>
.virtual-keyboard {
  position: fixed;
  bottom: 0;
  left: 50%;
  transform: translateX(-50%);
  z-index: 6000;
  width: 100%;
  border-radius: var(--radius-07) var(--radius-07) 0 0;
  /* The glass reaches the panel's edges; the keys stay clear of the bezel. */
  padding:
    var(--space-05)
    calc(var(--space-05) + var(--screen-inset))
    calc(var(--space-05) + var(--screen-inset));
  display: flex;
  flex-direction: column;
  gap: var(--space-01);
  overflow: hidden;
  touch-action: none;
}

/* The field's suggestions: three equal buttons on a faint fill, rounded as
   the keys are. The row opens and closes by its height, so the keyboard
   grows and shrinks instead of jumping. */
.keyboard-suggestions {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: var(--space-01);
  height: 44px;
  overflow: hidden;
}

.keyboard-suggestions-enter-active,
.keyboard-suggestions-leave-active {
  transition:
    height var(--transition-fast),
    margin-bottom var(--transition-fast),
    opacity var(--transition-fast);
}

/* Closed, the row takes no room at all: its height and the column's gap
   under it. */
.keyboard-suggestions-enter-from,
.keyboard-suggestions-leave-to {
  height: 0;
  margin-bottom: calc(-1 * var(--space-01));
  opacity: 0;
}

.keyboard-suggestion {
  display: flex;
  align-items: center;
  justify-content: center;
  min-width: 0;
  padding: 0 var(--space-03);
  border: none;
  border-radius: var(--radius-04);
  background: var(--color-fill-faint);
  color: var(--color-text);
  cursor: pointer;
}

.keyboard-suggestion-text {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* Header: Input + Backspace — same 10-column grid as rows */
.keyboard-header {
  display: grid;
  grid-template-columns: repeat(10, 1fr);
  gap: var(--space-01);
  align-items: stretch;
}

.keyboard-input-display {
  position: relative;
  grid-column: span 9;
}

.keyboard-reveal {
  position: absolute;
  top: 50%;
  right: var(--space-02);
  transform: translateY(-50%);
  color: var(--color-text-secondary);
}

/* The eye's room on both sides, so the centered value stays centered. */
.keyboard-input-display.has-reveal .keyboard-display-input {
  padding-inline: var(--space-07);
}

.keyboard-display-input {
  width: 100%;
  height: 100%;
  padding: var(--space-03) var(--space-04);
  border: 0px;
  box-shadow: inset 0 0 0 1px var(--color-border);
  border-radius: var(--radius-04);
  background: var(--color-inset);
  color: var(--color-text);
  font-size: var(--font-size-h3);
  text-align: center;
  caret-color: var(--color-text);
  animation: none;
}

.keyboard-display-input:focus {
  outline: none;
  caret-color: var(--color-text);
  animation: caret-blink 1.2s ease-in-out infinite;
}

@keyframes caret-blink {
  0%, 100% { caret-color: var(--color-text); }
  50% { caret-color: transparent; }
}

/* Keyboard rows */
.keyboard-keys {
  display: flex;
  flex-direction: column;
  gap: var(--space-01);
}

.keyboard-row {
  display: grid;
  grid-template-columns: repeat(10, 1fr);
  gap: var(--space-01);
}

/* Base key style — character keys (solo) */
.keyboard-key {
  min-width: 0;
  height: 48px;
  box-sizing: border-box;
  padding: var(--space-02);
  overflow: hidden;
  background: var(--color-surface);
  box-shadow: var(--shadow-key);
  border: none;
  border-radius: var(--radius-04);
  color: var(--color-text);
  cursor: pointer;
  user-select: none;
  -webkit-tap-highlight-color: transparent;
  touch-action: manipulation;
  display: flex;
  align-items: center;
  justify-content: center;
}

.keyboard-key:active {
  background: var(--color-key-pressed);
  box-shadow: none;
}

/* Special keys — shared "button" style */
.key-backspace,
.key-caps,
.key-enter,
.key-shift,
.key-mode,
.key-dismiss {
  background: var(--color-key-function);
  box-shadow: none;
  color: var(--color-text-on-contrast);
}

/* Left-side keys: align bottom-left */
.key-caps,
.key-shift,
.key-mode {
  align-items: flex-end;
  justify-content: flex-start;
}

/* Right-side keys: align bottom-right */
.key-backspace,
.key-enter,
.key-dismiss {
  align-items: flex-end;
  justify-content: flex-end;
}

.key-backspace:active,
.key-caps:active,
.key-shift:active,
.key-mode:active,
.key-dismiss:active {
  background: var(--color-key-active);
  color: var(--color-surface);
}

/* Caps Lock / #+= / 123 */
.key-caps {
  position: relative;
}

/* Enter / Submit arrow */
.key-enter {
  background: var(--color-brand);
  color: var(--color-text-on-brand);
}

.key-enter:active {
  opacity: 0.8;
}

/* Space bar — spans 6 columns in the 10-column grid */
.key-space {
  grid-column: span 6;
}

/* Caps Lock active state */
.caps-active {
  background: var(--color-key-active);
  box-shadow: none;
  color: var(--color-surface);
}

.caps-active :deep(svg) {
  opacity: 0.5;
}

/* Shift active state */
.shift-active {
  background: var(--color-key-active);
  box-shadow: none;
  color: var(--color-surface);
}

.shift-active :deep(svg) {
  opacity: 0.5;
}

/* Mode active state (numbers/symbols) */
.mode-active {
  background: var(--color-key-active);
  box-shadow: none;
  color: var(--color-surface);
}

/* ===== KEY PRESS POPUP ===== */
.key-press-popup {
  position: absolute;
  pointer-events: none;
  height: 64px;
  background: var(--color-surface);
  border-radius: var(--radius-03);
  box-shadow: var(--shadow-raised-01);
  display: flex;
  align-items: center;
  justify-content: center;
  color: var(--color-text);
  z-index: 10;
}

/* Stem connecting popup to key below */
.key-press-popup::after {
  content: '';
  position: absolute;
  bottom: -8px;
  left: 50%;
  transform: translateX(-50%);
  width: 16px;
  height: 8px;
  background: var(--color-surface);
  clip-path: polygon(0 0, 100% 0, 50% 100%);
}

/* ===== ACCENT POPUP ===== */
.accent-popup {
  position: absolute;
  display: flex;
  gap: 2px;
  background: var(--color-surface);
  border-radius: var(--radius-03);
  box-shadow: var(--shadow-raised-02);
  padding: 4px;
  z-index: 20;
  pointer-events: none;
}

.accent-option {
  width: 44px;
  height: 52px;
  display: flex;
  align-items: center;
  justify-content: center;
  border-radius: var(--radius-02);
  font-size: var(--font-size-h3);
  color: var(--color-text);
}

.accent-selected {
  background: var(--color-brand);
  color: var(--color-text-on-brand);
  border-radius: var(--radius-02);
}

/* ===== TRANSITIONS ===== */
/* A slide only, quick both ways: the keyboard stays opaque as it goes, as a
   phone's does. */
.keyboard-enter-active {
  transition: transform var(--transition-fast);
}

.keyboard-leave-active {
  transition: transform var(--transition-fast-leave);
}

.keyboard-enter-from,
.keyboard-leave-to {
  transform: translateX(-50%) translateY(100%);
}

/* ===== MOBILE ADJUSTMENTS ===== */
@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .virtual-keyboard {
    max-width: 100%;
    border-radius: var(--radius-07) var(--radius-07) 0 0;
  }

  .keyboard-key {
    height: 52px;
  }
}
</style>
