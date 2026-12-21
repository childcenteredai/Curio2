<template>
  <!-- "Need Help?" (ui/help-button.png), top-right on the room (phenomenon) screens of
       every version (routes with meta help: true). Lives above the pages (App.vue), so
       it stays clickable over the mic check, popups and Nova's speech. A click beeps (audio/beep.mp3) so an adult in the
       room hears that the child wants help. -->
  <button
    class="help-button"
    :class="{ ringing }"
    :style="{ '--s': scale }"
    aria-label="Need help?"
    @click="ring"
    @animationend="ringing = false"
  >
    <img src="/imgs/ui/help-button.png" alt="" />
  </button>
</template>

<script setup lang="ts">
import { ref, onMounted, onUnmounted } from 'vue'

/**
 * Sized and placed in the overlay's Figma px, at the scale FigmaStage gives its
 * default 1463×823 frame, so it matches the other buttons. The top-right corner it
 * takes is kept clear on those pages with --curio-help-clearance (theme.css).
 */
const FRAME = { width: 1463, height: 823 }

const scale = ref(1)
const fit = () => {
  scale.value = Math.min(window.innerWidth / FRAME.width, window.innerHeight / FRAME.height)
}

// One clip, rewound on every click, so repeated clicks beep at once
const beep = new Audio('/audio/beep.mp3')
beep.preload = 'auto'

/** Shakes the button while the beep plays (also feedback when the sound is off) */
const ringing = ref(false)

const ring = () => {
  beep.currentTime = 0
  beep.play().catch(error => console.error('Help beep did not play:', error))
  ringing.value = true
}

onMounted(() => {
  fit()
  window.addEventListener('resize', fit)
})

onUnmounted(() => {
  window.removeEventListener('resize', fit)
  beep.pause()
})
</script>

<style scoped>
/* The art is 1336×488 with transparent margins; the button box is the pill
   (288,120 → 1220,409), shown 233×72 like the user's mock (0.25), and the art
   overhangs it (the burst above the hand reaches the top margin). */
.help-button {
  --art: 0.25;
  position: fixed;
  right: calc(28px * var(--s));
  top: calc(28px * var(--s));
  z-index: 13000;
  width: calc(932px * var(--art) * var(--s));
  height: calc(289px * var(--art) * var(--s));
  padding: 0;
  border: none;
  border-radius: 999px;
  background: transparent;
  cursor: pointer;
  transition: transform 0.15s ease, filter 0.15s ease;
}

.help-button img {
  position: absolute;
  left: calc(-288px * var(--art) * var(--s));
  top: calc(-120px * var(--art) * var(--s));
  width: calc(1336px * var(--art) * var(--s));
  height: calc(488px * var(--art) * var(--s));
  max-width: none;
  pointer-events: none;
}

.help-button:hover {
  filter: brightness(1.08);
  transform: translateY(-2px) scale(1.03);
}

.help-button:active {
  transform: scale(0.97);
}

.help-button.ringing {
  animation: ring 0.6s ease-in-out 3;
}

.help-button:focus-visible {
  outline: 4px solid var(--curio-blue-rim);
  outline-offset: 3px;
}

@keyframes ring {
  0%, 100% { transform: rotate(0); }
  20% { transform: rotate(-6deg); }
  40% { transform: rotate(5deg); }
  60% { transform: rotate(-4deg); }
  80% { transform: rotate(3deg); }
}
</style>
