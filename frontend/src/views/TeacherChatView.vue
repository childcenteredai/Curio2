<template>
  <!-- Teacher version, the tab that isn't shared: the room's chat on its own (the
       picture is in the other tab, utils/teacherTabs.ts) -->
  <FigmaStage v-if="phenomenon">
    <template #overlay>
      <div v-if="!ended" class="chat-panel">
        <Conversation
          :key="phenomenon.id"
          :selectedImagePath="imagePath"
          :phenomenonId="phenomenon.id"
        />
      </div>
      <!-- When the browser won't let the tab close itself -->
      <div v-else class="ended">
        <div class="popup-card ended-note" role="status">
          This session has ended. You can close this tab.
        </div>
      </div>
    </template>
  </FigmaStage>
  <MicCheckModal v-if="phenomenon && !ended && !micCheckComplete" @done="handleMicCheckDone" />
</template>

<script setup lang="ts">
import { ref, computed, onUnmounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import FigmaStage from '../components/FigmaStage.vue'
import Conversation from '../components/Conversation.vue'
import MicCheckModal from '../components/MicCheckModal.vue'
import { PHENOMENA } from '../constants/phenomena'
import { useAppVersion } from '../utils/appVersion'
import { forgetTab, MIC_CHECK_SESSION_KEY } from '../utils/session'
import { listenToTeacherTabs } from '../utils/teacherTabs'

const route = useRoute()
const router = useRouter()
const { mapPath } = useAppVersion()

const phenomenon = computed(() => {
  const p = PHENOMENA[route.params.phenomenon as string]
  return p && p.area === route.params.area ? p : undefined
})
// Same per-room path as the chat screen of the question-asking version: the
// backend keys conversation history on it
const imagePath = computed(() => {
  const intro = phenomenon.value!.intro
  return (intro.characters ?? intro.background).src
})

const pageTitle = document.title
watch(
  phenomenon,
  p => {
    if (!p) router.replace(mapPath.value)
    else document.title = `${p.label} · chat`
  },
  { immediate: true }
)

// Normally done in the shared tab before the map (a new tab starts with a copy of
// its sessionStorage); asked here when this tab was opened some other way
const micCheckComplete = ref(sessionStorage.getItem(MIC_CHECK_SESSION_KEY) === '1')
const handleMicCheckDone = () => {
  sessionStorage.setItem(MIC_CHECK_SESSION_KEY, '1')
  micCheckComplete.value = true
}

// Finish Exploring or Restart in the shared tab: this tab forgets the run (the
// 30-minute clock included) and closes; it was opened by script, so it may
const ended = ref(false)
const stopListening = listenToTeacherTabs(message => {
  if (message.type !== 'ended' && message.type !== 'reset') return
  forgetTab()
  ended.value = true
  window.close()
})

onUnmounted(() => {
  stopListening()
  document.title = pageTitle
})
</script>

<style scoped>
/* The chat panel alone, centred; taller and wider than beside a picture */
.chat-panel {
  position: absolute;
  left: 0;
  right: 0;
  top: 0;
  bottom: 0;
  margin: auto;
  width: min(calc(100% - 96px), 760px);
  height: calc(100% - 64px);
}

.ended {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
}

.ended-note {
  width: auto;
  font-weight: 600;
  font-size: 30px;
  text-align: center;
}
</style>
