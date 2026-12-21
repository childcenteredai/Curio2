<template>
  <div class="explanation" :class="{ centered }">
    <div class="row">
      <!-- Arrows show only once Nova has finished the bullet (back: not on the
           first one). Hidden, not removed, so the bubble doesn't shift. -->
      <button
        class="arrow prev"
        :class="{ hidden: !showBack }"
        :disabled="!showBack"
        :tabindex="showBack ? 0 : -1"
        aria-label="Go back"
        @click="emit('back')"
      >
        <img src="/imgs/ui/arrow-button-hd.png" alt="" />
      </button>

      <div class="bubble-wrap">
        <div class="bubble">
          <!-- The whole bullet is laid out up front (rest kept invisible) so the
               bubble is its final size before the text types out. One line per
               sentence; keywords highlighted. -->
          <div class="text" :style="textStyle" :aria-label="parsed.plain" aria-live="polite">
            <p v-for="(sentence, i) in shownSentences" :key="i" class="sentence" aria-hidden="true">
              <span
                v-for="(piece, j) in sentence"
                :key="j"
                :class="{ keyword: piece.keyword, untyped: !piece.typed }"
              >{{ piece.text }}</span>
            </p>
          </div>
        </div>
        <img v-if="nova" class="nova" src="/imgs/nova/nova-peeking-hd.png" alt="Nova" />
      </div>

      <button
        class="arrow next beckon"
        :class="{ hidden: !ready }"
        :disabled="!ready"
        :tabindex="ready ? 0 : -1"
        :aria-label="isLast ? 'Finish and go back to the rooms' : 'Next'"
        @click="emit('next')"
      >
        <img src="/imgs/ui/arrow-button-hd.png" alt="" />
      </button>
    </div>
  </div>
</template>

<script setup lang="ts">
/**
 * Nova's explanation bubble (direct-instruction frames 03D/04D/05E/07B-09B):
 * one bullet at a time, with back / next arrows on either side that appear once
 * Nova has finished speaking. Place it in a FigmaStage's overlay slot.
 */
import { computed } from 'vue'
import { bubbleLineHeight, sentenceGap } from '../utils/explainLayout'
import { parseExplanation } from '../utils/explanationText'

const props = withDefaults(defineProps<{
  /** The bullet, keywords marked as **...** */
  text: string
  /** Characters of the plain text typed so far */
  typed: number
  canGoBack: boolean
  isLast: boolean
  /** Nova has finished this bullet: the arrows appear and next nudges for attention */
  ready: boolean
  /** Text size for this room (Figma px); smaller for rooms with long bullets */
  fontSize?: number
  /** Nova peeking over the bubble (not in the teacher-di version) */
  nova?: boolean
  /** Row in the middle of the window instead of along its bottom edge */
  centered?: boolean
}>(), { fontSize: 30, nova: true, centered: false })

const showBack = computed(() => props.ready && props.canGoBack)

const parsed = computed(() => parseExplanation(props.text))

/** Each sentence's runs, split where the typing has got to */
const shownSentences = computed(() =>
  parsed.value.sentences.map(sentence =>
    sentence.runs.flatMap(run => {
      const cut = Math.min(Math.max(props.typed - run.start, 0), run.text.length)
      return [
        { text: run.text.slice(0, cut), keyword: run.keyword, typed: true },
        { text: run.text.slice(cut), keyword: run.keyword, typed: false }
      ].filter(piece => piece.text)
    })
  )
)

const textStyle = computed(() => ({
  fontSize: `${props.fontSize}px`,
  lineHeight: `${bubbleLineHeight(props.fontSize)}px`,
  gap: `${sentenceGap(props.fontSize)}px`
}))

const emit = defineEmits<{ (e: 'back'): void; (e: 'next'): void }>()
</script>

<style scoped>
.explanation {
  position: absolute;
  inset: 0;
  pointer-events: none;
}

/* Arrows (81px circles), gaps and bubble from the Figma frame: 133 → 1386 on the
   1463 frame. Centred on the window, bottom-anchored, and the bubble grows upward
   for longer bullets with the arrows staying level with its middle.
   The box sizes here are also in BUBBLE (utils/explainLayout.ts), which measures
   bullets to keep the scene clear of the bubble: change both together. */
.row {
  position: absolute;
  left: 50%;
  bottom: 24px;
  margin-left: -598.5px;
  width: 1253px;
  display: flex;
  align-items: center;
}

/* Teacher-di explanation window: the bubble row is the page, so it sits in the
   middle (both ways; the Figma offset above is for Nova's frame) */
.centered .row {
  top: 50%;
  bottom: auto;
  margin-left: -626.5px;
  transform: translateY(-50%);
}

.bubble-wrap {
  position: relative;
  flex: 0 0 1008px;
  margin: 0 41px 0 42px;
}

.bubble {
  min-height: 160px;
  box-sizing: border-box;
  padding: 16px 24px 16px 53px;
  display: flex;
  align-items: center;
  background: #fcf0d9;
  border: 12px solid #03365f;
  border-radius: 40px;
  box-shadow: 0 6px 0 #03365f;
}

/* Sentences one under another; the gap (sentenceGap) keeps a wrapped sentence
   apart from the next one */
.text {
  display: flex;
  flex-direction: column;
  font-family: var(--curio-font-mono);
  font-weight: 700;
  font-size: 30px;
  line-height: 38px;
  color: var(--curio-navy);
  text-align: left;
}

.sentence {
  margin: 0;
}

/* Keywords (bold in the KG doc's Full Explanations): coloured text with no background,
   like the chat's highlights; amber because the chat's yellow is unreadable on cream */
.keyword {
  color: var(--curio-amber);
}

.untyped {
  visibility: hidden;
}

/* "nova chat 1": 333×222 at (209, 455), i.e. over the bubble's top-left edge */
.nova {
  position: absolute;
  left: -46px;
  top: -184px;
  width: 333px;
  height: 222px;
  pointer-events: none;
}

/* One arrow image (1536×1024 original, transparent margins), mirrored for "back"
   as in Figma. Shown at its Figma size, 163.5×109; the button is just the circle. */
.arrow {
  position: relative;
  flex: 0 0 81px;
  height: 81px;
  padding: 0;
  border: none;
  border-radius: 50%;
  background: transparent;
  cursor: pointer;
  pointer-events: auto;
  transition: transform 0.15s ease, opacity 0.3s ease, visibility 0.3s;
}

.arrow img {
  position: absolute;
  top: -14px;
  width: 163.5px;
  height: 109px;
  max-width: none;
  pointer-events: none;
}

.prev img { left: -42px; transform: scaleX(-1); }
.next img { left: -41px; }

.arrow:hover {
  transform: scale(1.08);
}

.arrow:active {
  transform: scale(0.94);
}

/* Gone at once when Nova starts a bullet (no clicks while she speaks), faded in
   when she's done */
.arrow.hidden {
  visibility: hidden;
  opacity: 0;
  pointer-events: none;
  transition: none;
  animation: none;
}

.arrow:focus-visible {
  outline: 5px solid var(--curio-yellow);
  outline-offset: 2px;
}

.next.beckon {
  animation: beckon 1.2s ease-in-out infinite;
}

@keyframes beckon {
  50% { transform: translateX(6px) scale(1.06); }
}
</style>
