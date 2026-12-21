<template>
  <!-- Teacher versions, the tab shared on screen: the room's picture fills the window
       (its chat or explanation is in a pop-up window, utils/teacherTabs.ts) -->
  <FigmaStage v-if="phenomenon">
    <SceneLayers :layout="phenomenon.intro" :alt="phenomenon.label" :glide="false" />

    <template #overlay>
      <button class="back-to-map" aria-label="Back to map" @click="router.push(mapPath)">
        <img class="default" src="/imgs/ui/back-to-map-button.png" alt="" />
        <img class="hover" src="/imgs/ui/back-to-map-button-hover.png" alt="" />
      </button>

      <!-- Only when this page load didn't open the pop-up window: the browser
           blocked it, or the picture was opened by its address or reloaded -->
      <button v-if="teacherWindowOpenedFor !== phenomenon.id" class="open-chat" @click="openPopup">
        <i :class="explains ? 'fa-solid fa-book-open' : 'fa-solid fa-comments'" aria-hidden="true" />
        {{ explains ? 'Open the explanation' : 'Open the chat' }}
      </button>

      <button
        class="finish-exploring"
        :aria-label="`Finish exploring the ${area.label}`"
        :disabled="finishing"
        @click="finish"
      >
        <img class="default" src="/imgs/ui/finish-exploring-button.png" alt="" />
        <img class="hover" src="/imgs/ui/finish-exploring-button-hover.png" alt="" />
      </button>
    </template>
  </FigmaStage>
</template>

<script setup lang="ts">
import { ref, computed, onUnmounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import FigmaStage from '../components/FigmaStage.vue'
import SceneLayers from '../components/SceneLayers.vue'
import { AREAS, PHENOMENA } from '../constants/phenomena'
import { useAppVersion } from '../utils/appVersion'
import { endActivity, finishArea } from '../utils/session'
import {
  teacherWindowOpenedFor,
  listenToTeacherTabs,
  openTeacherWindow,
  tellTeacherTabs
} from '../utils/teacherTabs'

const route = useRoute()
const router = useRouter()
const { version, mapPath, areaPath, donePath, teacherWindowPath } = useAppVersion()
/** teacher-di: the pop-up window is the explanation, not a chat */
const explains = computed(() => version.value === 'teacher-di')

const phenomenon = computed(() => {
  const p = PHENOMENA[route.params.phenomenon as string]
  return p && p.area === route.params.area ? p : undefined
})
const area = computed(() => AREAS[phenomenon.value?.area ?? 'house'])

// Tab titles tell the picture (to share) and the chat apart
const pageTitle = document.title
watch(
  phenomenon,
  p => {
    if (!p) router.replace(mapPath.value)
    else document.title = `${p.label} · picture`
  },
  { immediate: true }
)

const openPopup = () => {
  const p = phenomenon.value
  if (p) openTeacherWindow(version.value, teacherWindowPath(p.area, p.id), p.id)
}

// "Another room" in the chat's 10-minute check-in, or next on the explanation's
// last bullet, brings this tab back to the area's room selection
const stopListening = listenToTeacherTabs(version.value, message => {
  if (message.type === 'show-area') router.push(areaPath(message.area))
})

// Same as Finish Exploring on the room-selection screen: the area counts as
// completed and the activity ends (goodbye map, then sign-out); the pop-up closes
const finishing = ref(false)
const finish = async () => {
  if (finishing.value) return
  finishing.value = true
  if (!(await finishArea(area.value.id, version.value))) {
    console.error(`Could not record ${area.value.id} as finished`)
  }
  tellTeacherTabs(version.value, { type: 'ended' })
  endActivity(donePath.value)
  router.replace(donePath.value)
}

onUnmounted(() => {
  stopListening()
  document.title = pageTitle
})
</script>

<style scoped>
/* Small CSS pill top-right, left of "Need Help?" and on its middle line */
.open-chat {
  position: absolute;
  right: var(--curio-help-clearance);
  top: calc(var(--curio-help-middle) - 32px);
  display: flex;
  align-items: center;
  gap: 12px;
  height: 64px;
  padding: 0 28px;
  border: 4px solid var(--curio-blue-rim);
  border-radius: 999px;
  background: var(--curio-navy);
  box-shadow: 0 5px 0 rgba(10, 30, 50, 0.35);
  font-family: var(--curio-font-mono);
  font-weight: 700;
  font-size: 26px;
  color: #ffffff;
  cursor: pointer;
  transition: filter 0.15s ease, transform 0.15s ease;
}

.open-chat i {
  color: var(--curio-yellow);
}

.open-chat:hover {
  filter: brightness(1.2);
  transform: translateY(-2px);
}

.open-chat:focus-visible {
  outline: 4px solid var(--curio-yellow);
  outline-offset: 3px;
}
</style>
