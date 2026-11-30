<template>
  <div class="mic-check-overlay" role="presentation">
    <!-- Laid out at the mockup's size (card 1353 px wide), shown with a 440 px wide card -->
    <div
      ref="frame"
      class="mic-check-frame"
      :class="{ 'with-nova': hasNova }"
      :style="{ transform: `translate(-50%, -50%) scale(${scale})` }"
    >
      <div
        class="popup-card mic-check-dialog"
        role="dialog"
        aria-modal="true"
        aria-labelledby="mic-check-title"
        aria-describedby="mic-check-desc"
      >
        <h2 id="mic-check-title" class="mic-check-title">Microphone Check</h2>
        <p id="mic-check-desc" class="mic-check-desc">Please say a few words out loud</p>

        <label class="mic-check-label" for="mic-device-select">Microphone</label>
        <select
          id="mic-device-select"
          v-model="selectedDeviceId"
          class="mic-device-select"
          :disabled="deviceList.length === 0"
          @change="onDeviceChange"
        >
          <option v-if="deviceList.length === 0" value="">Loading devices…</option>
          <option
            v-for="d in deviceList"
            :key="d.deviceId"
            :value="d.deviceId"
          >
            {{ d.label || `Microphone ${d.deviceId.slice(0, 8)}…` }}
          </option>
        </select>

        <div class="mic-meter-track" aria-hidden="true">
          <div
            class="mic-meter-fill"
            :style="{ width: `${Math.min(100, meterPercent)}%` }"
            :class="{ active: voiceDetected }"
          />
        </div>
        <p v-if="errorMessage" class="mic-check-error" role="alert">{{ errorMessage }}</p>
        <p v-else class="mic-meter-status" :class="{ ok: voiceDetected }" aria-live="polite">
          {{ statusText }}
        </p>

        <div class="mic-check-actions">
          <button type="button" class="mic-check-btn secondary" @click="retryPermission">
            Retry access
          </button>
          <button type="button" class="mic-check-btn primary" @click="finish" :disabled="!canContinue">
            Continue
          </button>
        </div>

        <!-- Teacher version: no Nova -->
        <img v-if="hasNova" class="mic-check-nova" src="/imgs/nova/nova_microphone.png" alt="" />
      </div>
    </div>
  </div>
</template>

<script setup lang="ts">
import { ref, computed, onMounted, onUnmounted } from 'vue'
import { useAppVersion } from '../utils/appVersion'

const { hasNova } = useAppVersion()

const PREFERRED_MIC_KEY = 'curio_preferred_mic_device_id'

const emit = defineEmits<{
  (e: 'done'): void
}>()

const deviceList = ref<MediaDeviceInfo[]>([])
const selectedDeviceId = ref('')
const meterPercent = ref(0)
const voiceDetected = ref(false)
const errorMessage = ref('')
const streamRef = ref<MediaStream | null>(null)

let audioContext: AudioContext | null = null
let analyser: AnalyserNode | null = null
let sourceNode: MediaStreamAudioSourceNode | null = null
let rafId: number | null = null
let deviceChangeHandler: (() => void) | null = null

/** Short enough for one line under the meter (an error replaces it) */
const statusText = computed(() => (voiceDetected.value ? 'We hear you!' : 'Listening…'))

/**
 * The dialog is laid out in the mockup's pixels (card 1353 px wide) and shown at the
 * mic check's size from before the redesign: a 440 px wide card, on any screen. Only a
 * window too small for that shrinks it further.
 */
const MOCKUP_CARD_WIDTH = 1353
const CARD_WIDTH = 440
const frame = ref<HTMLElement | null>(null)
const scale = ref(CARD_WIDTH / MOCKUP_CARD_WIDTH)
let frameObserver: ResizeObserver | null = null
const fitFrame = () => {
  const el = frame.value
  if (!el || !el.offsetWidth || !el.offsetHeight) return
  const fitWindow = Math.min(window.innerWidth / el.offsetWidth, window.innerHeight / el.offsetHeight)
  scale.value = Math.min(CARD_WIDTH / MOCKUP_CARD_WIDTH, fitWindow)
}

/** Allow continue once we have a live stream (permission OK). Voice detection is feedback, not a gate. */
const canContinue = computed(() => !!streamRef.value && streamRef.value.getAudioTracks().length > 0)

const refreshInputDevices = async () => {
  try {
    const all = await navigator.mediaDevices.enumerateDevices()
    const inputs = all.filter((d) => d.kind === 'audioinput')
    deviceList.value = inputs
    if (!selectedDeviceId.value && inputs.length > 0) {
      const stored = localStorage.getItem(PREFERRED_MIC_KEY)
      const matchStored = stored && inputs.some((d) => d.deviceId === stored)
      selectedDeviceId.value = matchStored ? stored! : inputs[0]!.deviceId
    } else if (selectedDeviceId.value && !inputs.some((d) => d.deviceId === selectedDeviceId.value)) {
      selectedDeviceId.value = inputs[0]?.deviceId ?? ''
    }
  } catch (e) {
    console.error('enumerateDevices failed:', e)
  }
}

const stopMeter = () => {
  if (rafId != null) {
    cancelAnimationFrame(rafId)
    rafId = null
  }
  if (sourceNode) {
    try {
      sourceNode.disconnect()
    } catch {
      /* ignore */
    }
    sourceNode = null
  }
  if (analyser) {
    try {
      analyser.disconnect()
    } catch {
      /* ignore */
    }
    analyser = null
  }
  if (audioContext && audioContext.state !== 'closed') {
    audioContext.close().catch(() => {})
    audioContext = null
  }
}

const stopStream = () => {
  stopMeter()
  if (streamRef.value) {
    streamRef.value.getTracks().forEach((t) => t.stop())
    streamRef.value = null
  }
}

const startMeter = (stream: MediaStream) => {
  stopMeter()
  const AC = window.AudioContext || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext
  audioContext = new AC()
  analyser = audioContext.createAnalyser()
  analyser.fftSize = 512
  analyser.smoothingTimeConstant = 0.65
  sourceNode = audioContext.createMediaStreamSource(stream)
  sourceNode.connect(analyser)

  const data = new Uint8Array(analyser.frequencyBinCount)
  /** Hysteresis: “hearing you” only while level stays up; drops when quiet (e.g. after switching mic). */
  const LEVEL_SPEAK = 10
  const LEVEL_SILENT = 6
  const tick = () => {
    if (!analyser) return
    analyser.getByteFrequencyData(data)
    let sum = 0
    for (let i = 0; i < data.length; i++) sum += data[i] ?? 0
    const avg = sum / data.length
    const pct = (avg / 255) * 100 * 2.2
    meterPercent.value = Math.min(100, pct)
    if (avg >= LEVEL_SPEAK) voiceDetected.value = true
    else if (avg <= LEVEL_SILENT) voiceDetected.value = false
    rafId = requestAnimationFrame(tick)
  }
  rafId = requestAnimationFrame(tick)
}

const attachStream = async (constraints: MediaStreamConstraints) => {
  errorMessage.value = ''
  voiceDetected.value = false
  meterPercent.value = 0
  stopStream()
  try {
    const stream = await navigator.mediaDevices.getUserMedia(constraints)
    streamRef.value = stream
    await refreshInputDevices()
    startMeter(stream)
  } catch (e) {
    const msg = e instanceof Error ? e.message : String(e)
    errorMessage.value = `Could not use the microphone: ${msg}. Check browser permissions or pick another device.`
    console.error('getUserMedia failed:', e)
  }
}

const openMic = async () => {
  const id = selectedDeviceId.value
  const audio: MediaTrackConstraints | boolean = id
    ? { deviceId: { exact: id }, echoCancellation: true, noiseSuppression: true }
    : { echoCancellation: true, noiseSuppression: true }
  await attachStream({ audio })
}

const onDeviceChange = async () => {
  if (!selectedDeviceId.value) return
  localStorage.setItem(PREFERRED_MIC_KEY, selectedDeviceId.value)
  await openMic()
}

const retryPermission = async () => {
  voiceDetected.value = false
  meterPercent.value = 0
  await refreshInputDevices()
  await openMic()
}

const finish = () => {
  if (selectedDeviceId.value) {
    localStorage.setItem(PREFERRED_MIC_KEY, selectedDeviceId.value)
  }
  stopStream()
  emit('done')
}

onMounted(async () => {
  fitFrame()
  // The frame grows when an error line appears, so watch its size as well as the window's
  if (frame.value) {
    frameObserver = new ResizeObserver(fitFrame)
    frameObserver.observe(frame.value)
  }
  window.addEventListener('resize', fitFrame)

  if (!navigator.mediaDevices?.getUserMedia) {
    errorMessage.value = 'This browser does not support microphone access.'
    return
  }
  deviceChangeHandler = () => {
    void refreshInputDevices()
  }
  navigator.mediaDevices.addEventListener('devicechange', deviceChangeHandler)
  await refreshInputDevices()
  await openMic()
})

onUnmounted(() => {
  frameObserver?.disconnect()
  window.removeEventListener('resize', fitFrame)
  if (deviceChangeHandler) {
    navigator.mediaDevices.removeEventListener('devicechange', deviceChangeHandler)
    deviceChangeHandler = null
  }
  stopStream()
})
</script>

<style scoped>
/* Mic check from the 2026-11 mockup: the shared popup card (assets/popup.css) with
   a thicker frame, sky-blue controls and Nova holding a microphone at the
   bottom-left. Sizes are the mockup's pixels; the frame scales them down (fitFrame). */
.mic-check-overlay {
  position: fixed;
  inset: 0;
  z-index: 12500;
  background: rgba(10, 30, 50, 0.45);
  overflow: hidden;
  animation: fadeIn 0.25s ease;
}

/* Margins around the card; the wide left one is where Nova stands */
.mic-check-frame {
  position: absolute;
  left: 50%;
  top: 50%;
  width: max-content;
  padding: 30px;
}

.mic-check-frame.with-nova {
  padding: 30px 30px 20px 180px;
}

.mic-check-dialog {
  --popup-line: 7px;
  --popup-ring: 9px;
  --popup-glow: 10px;
  width: 1353px;
  padding: 34px 60px 95px;
  border-radius: 112px;
}

.mic-check-title {
  margin: 0;
  font-size: 62px;
  font-weight: 700;
  line-height: 1.2;
}

.mic-check-desc {
  margin: 34px 0 0;
  font-size: 47px;
  font-weight: 600;
  line-height: 1.2;
}

.mic-check-label {
  display: block;
  margin-top: 70px;
  font-size: 46px;
  font-weight: 600;
  line-height: 1.2;
}

.mic-device-select {
  display: block;
  box-sizing: border-box;
  width: 794px;
  height: 119px;
  margin: 26px auto 0;
  padding: 0 110px 0 47px;
  appearance: none;
  border: 6px solid var(--curio-sky);
  border-radius: 999px;
  background: var(--curio-card)
    url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 40 26'%3E%3Cpath d='M4 4l16 17L36 4' fill='none' stroke='%23131e31' stroke-width='6' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E")
    no-repeat right 37px center / 40px 26px;
  font-family: var(--curio-font-mono);
  font-size: 45px;
  font-weight: 700;
  color: var(--curio-ink);
  text-overflow: ellipsis;
  cursor: pointer;
}

.mic-device-select:disabled {
  cursor: default;
  opacity: 0.6;
}

.mic-meter-track {
  box-sizing: border-box;
  width: 794px;
  height: 55px;
  margin: 24px auto 0;
  padding: 8px 9px;
  border: 5px solid var(--curio-sky);
  border-radius: 999px;
  background: var(--curio-sky-wash);
}

.mic-meter-fill {
  height: 100%;
  width: 0%;
  border-radius: 999px;
  background: var(--curio-meter);
  transition: width 0.06s ease-out, background 0.2s ease;
}

/* Turns green while a voice is heard */
.mic-meter-fill.active {
  background: #22a95a;
}

.mic-meter-status {
  margin: 12px 0 0;
  font-size: 46px;
  font-weight: 700;
  line-height: 1.2;
}

.mic-meter-status.ok {
  color: #1d8a4b;
}

/* Kept to the controls' width so Nova's wing never covers it */
.mic-check-error {
  max-width: 794px;
  margin: 16px auto 0;
  font-size: 30px;
  font-weight: 600;
  line-height: 1.25;
  color: #b00020;
}

.mic-check-actions {
  display: flex;
  gap: 15px;
  width: 804px;
  margin: 20px auto 0;
}

.mic-check-btn {
  flex: 1;
  height: 97px;
  padding: 0 20px;
  white-space: nowrap;
  border: 5px solid var(--curio-sky);
  border-radius: 999px;
  background: var(--curio-card);
  color: var(--curio-ink);
  font-family: var(--curio-font-mono);
  font-size: 41px;
  font-weight: 700;
  cursor: pointer;
  transition: background 0.15s ease, transform 0.15s ease, opacity 0.15s ease;
}

.mic-check-btn.primary {
  background: var(--curio-sky-soft);
}

.mic-check-btn:hover:not(:disabled) {
  transform: translateY(-2px);
}

.mic-check-btn.secondary:hover {
  background: #e6f7fe;
}

.mic-check-btn.primary:hover:not(:disabled) {
  background: #7fd8fb;
}

.mic-check-btn:active:not(:disabled) {
  transform: translateY(1px);
}

.mic-check-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}

.mic-device-select:focus-visible,
.mic-check-btn:focus-visible {
  outline: 5px solid var(--curio-frame-deep);
  outline-offset: 4px;
}

/* Standing on the card's bottom-left corner, outside the controls */
.mic-check-nova {
  position: absolute;
  left: -262px;
  bottom: -43px;
  width: 648px;
  pointer-events: none;
}

@keyframes fadeIn {
  from {
    opacity: 0;
  }
  to {
    opacity: 1;
  }
}
</style>
