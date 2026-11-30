import { ref } from 'vue'

/**
 * Teacher version, two tabs: the tab the teacher shares on screen shows the map and
 * then the room's picture full-window; the chat runs in a second tab of its own
 * that is never shared. Every room opens its chat in that same second tab (it is
 * reused by name), and the two tabs tell each other about ends and restarts.
 */

const CHAT_TAB_NAME = 'curio-teacher-chat'
const CHANNEL_NAME = 'curio-teacher-tabs'

export type TeacherTabMessage =
  /** From the chat ("Another room" in the 10-minute check-in): back to the map */
  | { type: 'show-map' }
  /** Finish Exploring: the activity is over, the chat tab closes */
  | { type: 'ended' }
  /** Restart on the map: progress starts over, the chat tab forgets and closes */
  | { type: 'reset' }

/** Room whose chat this page load opened; null when none was, or the browser blocked it */
export const chatOpenedFor = ref<string | null>(null)

/**
 * Opens (or re-points) the chat tab at `url`. Call it straight from the click: a
 * browser only lets a page open a tab in response to one. Without noopener, so a
 * new tab starts with a copy of this tab's sessionStorage (mic check done).
 */
export function openChatTab(url: string, room: string): boolean {
  const tab = window.open(url, CHAT_TAB_NAME)
  chatOpenedFor.value = tab ? room : null
  return tab !== null
}

export function tellTeacherTabs(message: TeacherTabMessage): void {
  try {
    const channel = new BroadcastChannel(CHANNEL_NAME)
    channel.postMessage(message)
    channel.close()
  } catch {
    // No BroadcastChannel: the other tab just doesn't hear about it
  }
}

/** Messages from the other teacher tabs (never this tab's own); returns the unsubscribe */
export function listenToTeacherTabs(handler: (message: TeacherTabMessage) => void): () => void {
  try {
    const channel = new BroadcastChannel(CHANNEL_NAME)
    channel.onmessage = event => handler(event.data as TeacherTabMessage)
    return () => channel.close()
  } catch {
    return () => {}
  }
}
