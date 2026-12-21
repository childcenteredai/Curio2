import { ref } from 'vue'
import type { Area } from '../constants/phenomena'
import type { AppVersion } from './appVersion'

/**
 * Teacher versions: the browser tab the teacher shares on screen shows the map, the
 * room selection and then the room's picture full-window; a separate pop-up window,
 * never shared, holds the room's chat ('teacher') or its explanation ('teacher-di').
 * Every room opens in that same window (it is reused by name), and the two tell
 * each other about ends and restarts. Window and channel names include the version,
 * so the two teacher versions open side by side don't mix.
 */

const windowName = (version: AppVersion) => `curio-${version}-window`
const channelName = (version: AppVersion) => `curio-${version}-tabs`

/** Design size (overlay px) of the shared tab's pages: FigmaStage's default frame */
const SHARED_FRAME = { width: 1463, height: 823 }

/**
 * Content of the pop-up window in overlay px; the views use it as their FigmaStage
 * frame, so it fills the window and scales with it.
 * - chat: the question-asking chat panel (528×699 beside the picture) with a margin
 * - explain: the explanation bubble row (1253 wide; the tallest bubble of any room is
 *   about 250) under a one-line heading
 */
export const TEACHER_WINDOW = {
  chat: { width: 560, height: 731 },
  explain: { width: 1301, height: 400 }
} as const

/**
 * Window features for the pop-up: its content is as big as that component looks in
 * the shared tab right now (same scale), and it sits in the bottom-right corner of
 * the screen, out of the way of the shared tab's middle. Kept within the screen.
 */
function popupFeatures(version: AppVersion): string {
  const design = version === 'teacher-di' ? TEACHER_WINDOW.explain : TEACHER_WINDOW.chat
  const scale = Math.max(
    Math.min(window.innerWidth / SHARED_FRAME.width, window.innerHeight / SHARED_FRAME.height),
    0.5
  )
  const s = window.screen as Screen & { availLeft?: number; availTop?: number }
  // Room left for the window's own title and address bars
  const chrome = 90
  const width = Math.round(Math.min(design.width * scale, s.availWidth - 16))
  const height = Math.round(Math.min(design.height * scale, s.availHeight - chrome))
  const left = (s.availLeft ?? 0) + s.availWidth - width - 16
  const top = (s.availTop ?? 0) + s.availHeight - height - chrome
  return `popup,width=${width},height=${height},left=${Math.max(left, 0)},top=${Math.max(top, 0)}`
}

/** Room whose window this page load opened; null when none was, or the browser blocked it */
export const teacherWindowOpenedFor = ref<string | null>(null)

/**
 * Opens the pop-up window at `url`, or re-points it when it is already open (it then
 * keeps the size and place the teacher gave it). Call it straight from the click: a
 * browser only lets a page open a window in response to one. Without noopener, so a
 * new window starts with a copy of this tab's sessionStorage (session id, mic check).
 */
export function openTeacherWindow(version: AppVersion, url: string, room: string): boolean {
  const popup = window.open(url, windowName(version), popupFeatures(version))
  popup?.focus()
  teacherWindowOpenedFor.value = popup ? room : null
  return popup !== null
}

export type TeacherTabMessage =
  /** From the pop-up, back to the area's room selection in the shared tab: "Another
   *  room" in the chat's 10-minute check-in, or next on the last bullet */
  | { type: 'show-area'; area: Area }
  /** Finish Exploring: the activity is over, the pop-up closes */
  | { type: 'ended' }
  /** Restart on the map: progress starts over, the pop-up forgets and closes */
  | { type: 'reset' }

export function tellTeacherTabs(version: AppVersion, message: TeacherTabMessage): void {
  try {
    const channel = new BroadcastChannel(channelName(version))
    channel.postMessage(message)
    channel.close()
  } catch {
    // No BroadcastChannel: the other window just doesn't hear about it
  }
}

/** Messages from this version's other tab or window (never this one's own); returns the unsubscribe */
export function listenToTeacherTabs(
  version: AppVersion,
  handler: (message: TeacherTabMessage) => void
): () => void {
  try {
    const channel = new BroadcastChannel(channelName(version))
    channel.onmessage = event => handler(event.data as TeacherTabMessage)
    return () => channel.close()
  } catch {
    return () => {}
  }
}
