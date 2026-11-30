<template>
  <FigmaStage :width="1463" :height="889" :crop-top="0.25">
    <template #default="{ visible }">
      <!-- All map states stacked; only the active one is visible, so hover swaps instantly -->
      <img
        v-for="(src, key) in MAP.images"
        :key="key"
        class="map-layer"
        :class="{ visible: src === activeImage }"
        :src="src"
        alt=""
      />

      <!-- Teacher version: a button per room opens it straight from the map -->
      <template v-if="interactive && roomsOnMap">
        <button
          v-for="p in openRooms"
          :key="p.id"
          class="room-button"
          :style="roomButtonStyle(p, visible)"
          :aria-label="`Explore the ${p.label.toLowerCase()}`"
          @click="enterRoom(p)"
        >
          <img :src="p.mapButton.src" alt="" />
        </button>
      </template>
      <template v-else-if="interactive">
        <button
          v-for="area in openAreas"
          :key="area"
          class="area-hitbox"
          :style="rectStyle(MAP.hitboxes[area])"
          :aria-label="`Explore the ${area}`"
          @mouseenter="hovered = area"
          @mouseleave="hovered = null"
          @focus="hovered = area"
          @blur="hovered = null"
          @click="enterArea(area)"
        />
      </template>
    </template>

    <template #overlay>
      <div v-if="narrating || needsStart" class="wash" />
      <NarrativeBubble
        v-if="narrating"
        layout="map"
        :lines="lines"
        @done="finishIntro"
      />
      <!-- Direct-instruction version never uses the mic, but the first click is
           still needed so the browser lets Nova speak -->
      <button v-if="needsStart" class="start-button" @click="handleStart">Let's start!</button>

      <!-- Starts this version over from the very beginning (testers, a new run) -->
      <button v-if="canRestart" class="restart-button" @click="confirmingRestart = true">
        <img src="/imgs/ui/restart_system.png" alt="Restart" />
      </button>
      <div
        v-if="confirmingRestart"
        class="restart-confirm"
        @click.self="confirmingRestart = false"
        @keydown.esc="confirmingRestart = false"
      >
        <div class="popup-card" role="dialog" aria-modal="true" aria-labelledby="restart-title">
          <div id="restart-title" class="confirm-title">Start over?</div>
          <div class="confirm-text">
            {{ restartFailed
              ? "Sorry, that didn't work. Please try again."
              : 'Your progress will be cleared and the adventure starts again from the beginning.' }}
          </div>
          <div class="confirm-actions">
            <button
              ref="cancelRestartButton"
              class="popup-button secondary"
              :disabled="restarting"
              @click="confirmingRestart = false"
            >
              Cancel
            </button>
            <button class="popup-button primary" :disabled="restarting" @click="restart">
              Restart
            </button>
          </div>
        </div>
      </div>
    </template>
  </FigmaStage>
  <MicCheckModal v-if="needsMicCheck" @done="handleMicCheckDone" />
</template>

<script setup lang="ts">
import { ref, computed, nextTick, onMounted, onUnmounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import FigmaStage from '../components/FigmaStage.vue'
import NarrativeBubble from '../components/NarrativeBubble.vue'
import MicCheckModal from '../components/MicCheckModal.vue'
import { MAP, phenomenaInArea, type Area, type Phenomenon } from '../constants/phenomena'
import { useAppVersion } from '../utils/appVersion'
import { openChatTab, tellTeacherTabs } from '../utils/teacherTabs'
import {
  fetchProgress,
  restartProgress,
  signOut,
  MIC_CHECK_SESSION_KEY,
  type Progress
} from '../utils/session'
import { rectStyle, introPlayed, markIntroPlayed } from '../utils/stage'

const DIRECT_STARTED_SESSION_KEY = 'curio_direct_started'
/** Nova's last line (direct / teacher version: the map alone) stays up this long before sign-out */
const GOODBYE_PAUSE_MS = 3000

const route = useRoute()
const router = useRouter()
const {
  version,
  areaPath,
  roomPath,
  chatPath,
  narrates,
  roomsOnMap,
  introKey: versionedKey
} = useAppVersion()
// Goodbye screen after Finish Exploring: Nova's last words stay up, nothing is clickable
const ended = route.meta.ended === true

const progress = ref<Progress | null>(null)
const hovered = ref<Area | null>(null)
const narrating = ref(false)
const interactive = ref(false)
// Both chat versions (qa, teacher) use voice input
const needsMicCheck = ref(
  !ended && version.value !== 'direct' && sessionStorage.getItem(MIC_CHECK_SESSION_KEY) !== '1'
)
const needsStart = ref(
  !ended && version.value === 'direct' && sessionStorage.getItem(DIRECT_STARTED_SESSION_KEY) !== '1'
)

const completed = computed(() =>
  (['house', 'garden'] as Area[]).filter(a => progress.value?.[a].completed)
)
const openAreas = computed(() =>
  (['house', 'garden'] as Area[]).filter(a => !completed.value.includes(a))
)
// Teacher version: the room buttons of the areas not finished yet
const openRooms = computed(() => openAreas.value.flatMap(phenomenaInArea))

const ROOM_BUTTON = { w: 172, h: 48 }
const EDGE = 12
type Bounds = { left: number; top: number; right: number; bottom: number }

// Pulled back inside the window when the cover crop would cut a button off
const roomButtonStyle = (p: Phenomenon, visible: Bounds) => {
  const clamp = (v: number, lo: number, hi: number) => Math.min(Math.max(v, lo), hi)
  const [x, y] = p.mapButton.at
  return rectStyle([
    clamp(x, visible.left + EDGE, visible.right - ROOM_BUTTON.w - EDGE),
    clamp(y, visible.top + EDGE, visible.bottom - ROOM_BUTTON.h - EDGE),
    ROOM_BUTTON.w,
    ROOM_BUTTON.h
  ])
}

// One area finished: Nova points the child at the other one
const lines = computed(() => {
  if (ended || !openAreas.value.length) return MAP.allDone
  if (completed.value.length === 1 && openAreas.value[0]) return MAP.returnVisit(openAreas.value[0])
  return MAP.firstVisit
})

const activeImage = computed(() => {
  // No artwork with both areas completed; nothing is clickable in that state
  if (!openAreas.value.length) return MAP.images.default
  if (completed.value.includes('house')) return MAP.images.houseCompleted
  if (completed.value.includes('garden')) return MAP.images.gardenCompleted
  if (!interactive.value) return MAP.images.default
  if (hovered.value === 'house') return MAP.images.houseHover
  if (hovered.value === 'garden') return MAP.images.gardenHover
  return MAP.images.default
})

const introKey = computed(() => versionedKey(`map:${completed.value.join(',')}`))

const startIntro = () => {
  // Direct / teacher version: no scripted lines, so the map is clickable straight away
  if (!narrates.value) {
    if (ended) leaveAfterGoodbye()
    else interactive.value = true
    return
  }
  if (ended) {
    narrating.value = true
  } else if (introPlayed(introKey.value)) {
    interactive.value = true
  } else {
    narrating.value = true
  }
}

// After the goodbye the child is signed out and lands on the lab's login page (the
// next sign-in opens the lab's app list, not this app). Without a sign-in (local
// dev) the goodbye screen just stays.
let leaveTimer: ReturnType<typeof setTimeout> | null = null
const leaveAfterGoodbye = () => {
  leaveTimer = setTimeout(async () => {
    const signOutPage = await signOut()
    if (signOutPage) window.location.assign(signOutPage)
  }, GOODBYE_PAUSE_MS)
}
onUnmounted(() => {
  if (leaveTimer) clearTimeout(leaveTimer)
})

const finishIntro = () => {
  if (ended) {
    leaveAfterGoodbye()
    return
  }
  markIntroPlayed(introKey.value)
  narrating.value = false
  interactive.value = true
}

// The mic check is the child's first click, which also unlocks audio autoplay for Nova
const handleMicCheckDone = () => {
  sessionStorage.setItem(MIC_CHECK_SESSION_KEY, '1')
  needsMicCheck.value = false
  startIntro()
}

const handleStart = () => {
  sessionStorage.setItem(DIRECT_STARTED_SESSION_KEY, '1')
  needsStart.value = false
  startIntro()
}

const enterArea = (area: Area) => {
  router.push(areaPath(area))
}

// Teacher version: the room's picture replaces the map in this (shared) tab and
// its chat opens in the chat tab, still inside the click so the browser allows it
const enterRoom = (p: Phenomenon) => {
  openChatTab(chatPath(p.area, p.id), p.id)
  router.push(roomPath(p.area, p.id))
}

// Restart: not on the goodbye screen, and not behind the mic check / start button
const canRestart = computed(
  () => !ended && progress.value !== null && !needsMicCheck.value && !needsStart.value
)
const confirmingRestart = ref(false)
const restarting = ref(false)
const restartFailed = ref(false)
const cancelRestartButton = ref<HTMLButtonElement | null>(null)

watch(confirmingRestart, async open => {
  restartFailed.value = false
  if (open) {
    await nextTick()
    cancelRestartButton.value?.focus()
  }
})

// Reloads the page once the backend has recorded it: Nova stops, and the map
// comes back as a first visit (mic check or start button, then the first intro)
const restart = async () => {
  restarting.value = true
  if (await restartProgress(version.value)) {
    // Teacher version: the chat tab forgets this run too and closes
    if (roomsOnMap.value) tellTeacherTabs({ type: 'reset' })
    window.location.reload()
    return
  }
  restarting.value = false
  restartFailed.value = true
}

onMounted(async () => {
  progress.value = await fetchProgress(version.value)
  if (!needsMicCheck.value && !needsStart.value) startIntro()
})
</script>

<style scoped>
.map-layer {
  position: absolute;
  inset: 0;
  width: 100%;
  height: 100%;
  object-fit: cover;
  opacity: 0;
  transition: opacity 0.25s ease;
}

.map-layer.visible {
  opacity: 1;
}

.area-hitbox {
  position: absolute;
  padding: 0;
  border: none;
  border-radius: 24px;
  background: transparent;
  cursor: pointer;
}

.area-hitbox:focus-visible {
  outline: 6px solid var(--curio-yellow);
}

/* Teacher version's room buttons: the exported art (ui/Kitchen.png etc., 172×48)
   with no hover art, so hover lifts and brightens it, like Restart */
.room-button {
  position: absolute;
  padding: 0;
  border: none;
  border-radius: 10px;
  background: transparent;
  cursor: pointer;
  transition: transform 0.15s ease, filter 0.15s ease;
}

.room-button img {
  display: block;
  width: 100%;
  height: 100%;
  pointer-events: none;
}

.room-button:hover {
  filter: brightness(1.15) drop-shadow(0 4px 8px rgba(10, 30, 50, 0.35));
  transform: translateY(-2px) scale(1.04);
}

.room-button:active {
  transform: scale(0.97);
}

.room-button:focus-visible {
  outline: 4px solid var(--curio-yellow);
  outline-offset: 3px;
}

.wash {
  position: absolute;
  inset: 0;
  background: rgba(255, 249, 239, 0.45);
}

/* Restart (the whole activity), top-right corner: the exported art
   ui/restart_system.png. As with Finish Exploring, the button box is the art's
   bbox (181,21 → 877,352 of 1060×371) and the transparent margins overhang it.
   There is no hover art, so hover lifts and brightens it. */
.restart-button {
  --art-scale: 0.32;
  position: absolute;
  right: 28px;
  top: 10px;
  width: calc(696px * var(--art-scale));
  height: calc(331px * var(--art-scale));
  padding: 0;
  border: none;
  background: transparent;
  cursor: pointer;
  transition: transform 0.15s ease, filter 0.15s ease;
}

.restart-button img {
  position: absolute;
  left: calc(-181px * var(--art-scale));
  top: calc(-21px * var(--art-scale));
  width: calc(1060px * var(--art-scale));
  height: calc(371px * var(--art-scale));
  max-width: none;
  pointer-events: none;
}

.restart-button:hover {
  filter: brightness(1.08);
  transform: translateY(-2px) scale(1.03);
}

.restart-button:active {
  transform: scale(0.97);
}

.restart-button:focus-visible {
  outline: 6px solid var(--curio-blue-rim);
  outline-offset: 4px;
  border-radius: 999px;
}

.restart-confirm {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  background: rgba(10, 30, 50, 0.45);
}

/* Same text sizes as the chat's Quick Check-in popup */
.confirm-title {
  font-weight: 700;
  font-size: 32px;
  line-height: 1.2;
  margin-bottom: 16px;
}

.confirm-text {
  font-weight: 600;
  font-size: 30px;
  line-height: 1.2;
  margin-bottom: 26px;
}

.confirm-actions {
  display: flex;
  justify-content: center;
  gap: 28px;
}

/* Yellow pill in the style of the map's Figma buttons (the popups moved to the
   blue 2026-11 look) */
.start-button {
  position: absolute;
  left: 50%;
  top: 50%;
  transform: translate(-50%, -50%);
  min-width: 360px;
  height: 104px;
  padding: 0 48px;
  border: 6px solid var(--curio-navy);
  border-radius: 999px;
  background: var(--curio-yellow);
  box-shadow: 0 7px 0 var(--curio-navy);
  font-family: var(--curio-font-mono);
  font-weight: 700;
  font-size: 40px;
  color: var(--curio-navy);
  cursor: pointer;
  transition: filter 0.15s ease, box-shadow 0.15s ease;
}

.start-button:hover {
  filter: brightness(1.05);
}

.start-button:active {
  box-shadow: 0 2px 0 var(--curio-navy);
  translate: 0 5px;
}

.start-button:focus-visible {
  outline: 6px solid var(--curio-blue-rim);
  outline-offset: 4px;
}
</style>
