<template>
  <FigmaStage v-if="phenomenon" :align="phase === 'chat' ? 'left' : 'center'">
    <!-- House: the intro glides to the chat frame. Garden: the chat picture zooms in
         gently on entry, then glides back out for the chat -->
    <SceneLayers
      :layout="layout"
      :alt="phenomenon.label"
      :duration="zoomingIn ? ENTER_ZOOM_MS : undefined"
      :ease="zoomingIn ? ENTER_EASE : undefined"
    />

    <template #overlay>
      <Transition name="pop">
        <button
          v-if="phase === 'chat'"
          class="back-to-area"
          :aria-label="`Back to the ${area.label}`"
          @click="router.push(areaPath(area.id))"
        >
          <img :src="area.backButton" alt="" />
        </button>
      </Transition>

      <Transition name="slide">
        <div v-if="phase === 'chat' && micCheckComplete" class="chat-panel">
          <Conversation
            :key="phenomenon.id"
            :selectedImagePath="imagePath"
            :phenomenonId="phenomenon.id"
          />
        </div>
      </Transition>
    </template>
  </FigmaStage>
  <MicCheckModal v-if="phase === 'chat' && !micCheckComplete" @done="handleMicCheckDone" />
</template>

<script setup lang="ts">
import { ref, computed, watch, onUnmounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import FigmaStage from '../components/FigmaStage.vue'
import SceneLayers from '../components/SceneLayers.vue'
import Conversation from '../components/Conversation.vue'
import MicCheckModal from '../components/MicCheckModal.vue'
import { AREAS, PHENOMENA } from '../constants/phenomena'
import { MIC_CHECK_SESSION_KEY } from '../utils/session'
import { useAppVersion } from '../utils/appVersion'
import { ENTER_EASE, ENTER_HOLD_MS, ENTER_ZOOM_MS, afterPaint, imageReady } from '../utils/stage'

/** How long the illustration is shown on its own before it zooms aside for the chat (every visit) */
const INTRO_MS = 2500

const route = useRoute()
const router = useRouter()
// Question-asking version (/); the teacher version splits it into TeacherRoomView + TeacherChatView
const { mapPath, areaPath } = useAppVersion()

const phenomenon = computed(() => {
  const p = PHENOMENA[route.params.phenomenon as string]
  return p && p.area === route.params.area ? p : undefined
})
const area = computed(() => AREAS[phenomenon.value?.area ?? 'house'])
// Stable per-room path; the backend keys conversation history on it
const imagePath = computed(() => {
  const intro = phenomenon.value!.intro
  return (intro.characters ?? intro.background).src
})

// 'arrive' only for rooms that zoom in on entry (garden): the picture before the zoom
const phase = ref<'arrive' | 'intro' | 'chat'>('intro')
const layout = computed(() => {
  const p = phenomenon.value!
  if (phase.value === 'chat') return p.chat
  if (p.enter) return phase.value === 'arrive' ? p.enter.from : p.enter.to
  return p.intro
})
const zoomingIn = computed(() => !!phenomenon.value?.enter && phase.value === 'intro')

const micCheckComplete = ref(sessionStorage.getItem(MIC_CHECK_SESSION_KEY) === '1')
const handleMicCheckDone = () => {
  sessionStorage.setItem(MIC_CHECK_SESSION_KEY, '1')
  micCheckComplete.value = true
}

let timer: ReturnType<typeof setTimeout> | null = null

watch(
  phenomenon,
  p => {
    if (timer) clearTimeout(timer)
    if (!p) {
      router.replace(mapPath.value)
      return
    }
    const toChat = (ms: number) => {
      timer = setTimeout(() => {
        phase.value = 'chat'
      }, ms)
    }
    if (!p.enter) {
      phase.value = 'intro'
      toChat(INTRO_MS)
      return
    }
    // Garden: the zoom starts once the picture is on screen
    phase.value = 'arrive'
    imageReady(p.enter.from.background.src).then(() =>
      afterPaint(() => {
        if (phenomenon.value?.id !== p.id || phase.value !== 'arrive') return
        phase.value = 'intro'
        toChat(ENTER_ZOOM_MS + ENTER_HOLD_MS)
      })
    )
  },
  { immediate: true }
)

onUnmounted(() => {
  if (timer) clearTimeout(timer)
})
</script>

<style scoped>
/* "Room Selection Button" / "outdoor button" instances */
.back-to-area {
  position: absolute;
  left: 28px;
  top: 32px;
  width: 126px;
  height: 121px;
  padding: 0;
  border: none;
  background: transparent;
  cursor: pointer;
  transition: transform 0.2s ease;
}

.back-to-area:hover {
  transform: scale(1.06);
}

.back-to-area img {
  width: 100%;
  height: 100%;
  object-fit: contain;
}

/* Pinned to the right edge, below the "Need Help?" button (top-right, down to 100)
   and centred in the height left; grows a little on taller screens so the
   conversation has room, but never past the Figma proportions */
.chat-panel {
  position: absolute;
  right: 53px;
  top: 116px;
  bottom: 28px;
  margin: auto 0;
  width: 528px;
  height: min(calc(100% - 144px), 820px);
}

.slide-enter-active {
  transition: transform 0.6s cubic-bezier(0.2, 0.9, 0.3, 1.2), opacity 0.4s ease;
  /* Lands as the illustration's zoom (--curio-glide) finishes */
  transition-delay: 0.8s;
}

.slide-enter-from {
  transform: translateX(120px);
  opacity: 0;
}

.pop-enter-active {
  transition: transform 0.4s ease, opacity 0.4s ease;
  transition-delay: 0.9s;
}

.pop-enter-from {
  transform: scale(0.6);
  opacity: 0;
}
</style>
