<template>
  <!-- Teacher-di version, the pop-up window that isn't shared: the room's explanation
       for the teacher to read aloud, one bullet at a time with back / next. No voice,
       no typing out: each bullet shows whole. The picture is in the shared tab
       (utils/teacherTabs.ts). The window is opened at the bubble row's size. -->
  <FigmaStage v-if="phenomenon" :width="TEACHER_WINDOW.explain.width" :height="TEACHER_WINDOW.explain.height">
    <template #overlay>
      <template v-if="state === 'reading'">
        <div class="heading">
          {{ phenomenon.label }}
          <span class="count">{{ step + 1 }} / {{ bullets.length }}</span>
        </div>
        <div class="bubble-area">
          <ExplanationBubble
            :text="bullets[step]?.text ?? ''"
            :typed="plainLength"
            :can-go-back="step > 0"
            :is-last="step === bullets.length - 1"
            :ready="true"
            :font-size="fontSize"
            :nova="false"
            :centered="true"
            @back="goBack"
            @next="goNext"
          />
        </div>
      </template>

      <div v-else-if="state !== 'loading'" class="note">
        <div class="popup-card note-card" role="status">{{ NOTES[state] }}</div>
      </div>
    </template>
  </FigmaStage>
</template>

<script setup lang="ts">
import { ref, computed, onUnmounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import FigmaStage from '../components/FigmaStage.vue'
import ExplanationBubble from '../components/ExplanationBubble.vue'
import { PHENOMENA } from '../constants/phenomena'
import { useAppVersion } from '../utils/appVersion'
import { plainExplanation } from '../utils/explanationText'
import {
  fetchExplanation,
  forgetTab,
  logExplanationEvent,
  type ExplanationAction,
  type ExplanationBullet
} from '../utils/session'
import { TEACHER_WINDOW, listenToTeacherTabs, tellTeacherTabs } from '../utils/teacherTabs'
import { fitBubbleText } from '../utils/explainLayout'

type State = 'loading' | 'reading' | 'failed' | 'finished' | 'ended'

const NOTES: Record<Exclude<State, 'loading' | 'reading'>, string> = {
  failed: "The explanation didn't load. Please reload this window.",
  finished: "That's the whole explanation. Pick the next room in the shared tab.",
  ended: 'This session has ended. You can close this window.'
}

const route = useRoute()
const router = useRouter()
const { version, mapPath } = useAppVersion()

const phenomenon = computed(() => {
  const p = PHENOMENA[route.params.phenomenon as string]
  return p && p.area === route.params.area ? p : undefined
})

const state = ref<State>('loading')
const bullets = ref<ExplanationBullet[]>([])
const step = ref(0)
/** Same text size as the direct-instruction bubble for this room (its bullets fit ~210 px) */
const fontSize = ref(30)
/** The whole bullet is shown: the bubble counts typed characters of the plain text */
const plainLength = computed(() => plainExplanation(bullets.value[step.value]?.text ?? '').length)
let completeLogged = false

const log = (action: ExplanationAction, at = step.value) => {
  if (phenomenon.value) logExplanationEvent(phenomenon.value.id, action, at, version.value)
}

/** Reaching the last bullet counts the room as explored in this version (progress) */
const show = (index: number) => {
  step.value = index
  if (index === bullets.value.length - 1 && !completeLogged) {
    completeLogged = true
    log('complete', index)
  }
}

const goNext = () => {
  if (step.value < bullets.value.length - 1) {
    log('next', step.value + 1)
    show(step.value + 1)
    return
  }
  // Past the last bullet: as in the direct-instruction version, back to the rooms,
  // here in the shared tab
  log('exit')
  if (phenomenon.value) {
    tellTeacherTabs(version.value, { type: 'show-area', area: phenomenon.value.area })
  }
  state.value = 'finished'
}

const goBack = () => {
  if (step.value === 0) return
  log('back', step.value - 1)
  show(step.value - 1)
}

// Tab titles tell the picture (to share) and the explanation apart
const pageTitle = document.title
watch(
  phenomenon,
  async p => {
    if (!p) {
      router.replace(mapPath.value)
      return
    }
    document.title = `${p.label} · explanation`
    state.value = 'loading'
    bullets.value = []
    step.value = 0
    completeLogged = false
    const loaded = await fetchExplanation(p.id)
    if (phenomenon.value !== p) return
    if (!loaded.length) {
      state.value = 'failed'
      return
    }
    const fit = await fitBubbleText(loaded.map(b => b.text))
    if (phenomenon.value !== p) return
    fontSize.value = fit.fontSize
    bullets.value = loaded
    state.value = 'reading'
    // Opening the explanation, as "Listen to Nova" in the direct-instruction version
    log('listen', 0)
    show(0)
  },
  { immediate: true }
)

// Finish Exploring or Restart in the shared tab: this window forgets the run and
// closes; it was opened by script, so it may
const stopListening = listenToTeacherTabs(version.value, message => {
  if (message.type !== 'ended' && message.type !== 'reset') return
  forgetTab()
  state.value = 'ended'
  window.close()
})

onUnmounted(() => {
  stopListening()
  document.title = pageTitle
})
</script>

<style scoped>
/* Room name and where the teacher is in it, one line above the bubble */
.heading {
  position: absolute;
  left: 0;
  right: 0;
  top: 14px;
  text-align: center;
  font-family: var(--curio-font-mono);
  font-weight: 700;
  font-size: 30px;
  line-height: 40px;
  color: var(--curio-navy);
}

.count {
  margin-left: 18px;
  font-size: 24px;
  opacity: 0.7;
}

/* The bubble row is centred in what's left below the heading */
.bubble-area {
  position: absolute;
  left: 0;
  right: 0;
  top: 60px;
  bottom: 0;
}

.note {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
}

.note-card {
  width: auto;
  max-width: 900px;
  font-weight: 600;
  font-size: 30px;
  text-align: center;
}
</style>
