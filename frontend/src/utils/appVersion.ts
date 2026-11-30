import { computed } from 'vue'
import { useRoute } from 'vue-router'

/**
 * App versions served side by side (ids match backend/phenomena.py VERSIONS):
 * - 'qa': question-asking with AI, at /
 * - 'direct': direct instruction with AI, at /direct. Map and room selection are
 *   the QA ones without Nova's scripted lines; Nova speaks only in the rooms.
 * - 'teacher': the question-asking chat run by a teacher, at /teacher. Only the
 *   map and chat: no Nova character or narration, Nova's chat replies are text
 *   only, and voice input is transcribed into a box the teacher can edit before
 *   sending. The rooms open straight from buttons on the map (no room selection);
 *   the room's picture fills the tab the teacher shares on screen and the chat
 *   opens in a tab of its own (utils/teacherTabs.ts).
 * The map is shared by all; qa and direct also share the room-selection screen.
 */
export type AppVersion = 'qa' | 'direct' | 'teacher'

const BASE: Record<AppVersion, string> = { qa: '', direct: '/direct', teacher: '/teacher' }

/** Map page of a version, for code outside a component (the router) */
export const mapPathFor = (version: AppVersion) => BASE[version] || '/'

/** The current route's version (set in router meta) and paths that stay inside it */
export function useAppVersion() {
  const route = useRoute()
  const version = computed<AppVersion>(() => (route.meta.version as AppVersion | undefined) ?? 'qa')
  const base = computed(() => BASE[version.value])

  return {
    version,
    mapPath: computed(() => mapPathFor(version.value)),
    /** Nova (the character and her spoken lines) on the map, area screens and
     *  popups; the teacher version has none, only her text replies in the chat */
    hasNova: computed(() => version.value !== 'teacher'),
    /** Nova's scripted lines on the map (welcome, welcome back, goodbye) and the
     *  area screens: question-asking version only. Elsewhere the map is clickable
     *  straight away and the goodbye is the completed map alone. */
    narrates: computed(() => version.value === 'qa'),
    /** Goodbye screen after Finish Exploring */
    donePath: computed(() => `${base.value}/done`),
    /** Teacher version: a button per room on the map, and the chat in its own tab */
    roomsOnMap: computed(() => version.value === 'teacher'),
    areaPath: (area: string) => `${base.value}/area/${area}`,
    roomPath: (area: string, room: string) => `${base.value}/area/${area}/${room}`,
    /** Teacher version: the room's chat, in the second tab */
    chatPath: (area: string, room: string) => `${base.value}/chat/${area}/${room}`,
    /** Scripted intros are tracked per version, so testing one doesn't skip the other's */
    introKey: (key: string) => (version.value === 'qa' ? key : `${version.value}:${key}`)
  }
}
