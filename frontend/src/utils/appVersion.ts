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
 *   sending. A room's picture fills the tab the teacher shares on screen and its
 *   chat opens in a pop-up window of its own (utils/teacherTabs.ts).
 * - 'teacher-di': the direct-instruction version run by a teacher, at /teacher-di.
 *   Laid out like 'teacher' (no Nova or narration, picture in the shared tab), but
 *   the pop-up window shows the explanation instead of a chat: one bullet at a time,
 *   with back / next and no voice or typing out, for the teacher to read aloud.
 * The map and the room-selection screen are shared by all.
 */
export type AppVersion = 'qa' | 'direct' | 'teacher' | 'teacher-di'

const BASE: Record<AppVersion, string> = {
  qa: '',
  direct: '/direct',
  teacher: '/teacher',
  'teacher-di': '/teacher-di'
}

/** Versions run by a teacher: the picture in the shared tab, chat or explanation in a second one */
const TEACHER_VERSIONS: AppVersion[] = ['teacher', 'teacher-di']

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
     *  popups; the teacher versions have none (in 'teacher' only her text replies
     *  in the chat) */
    hasNova: computed(() => !TEACHER_VERSIONS.includes(version.value)),
    /** Run by a teacher: rooms open as a picture in the shared tab plus a pop-up window */
    teacherRun: computed(() => TEACHER_VERSIONS.includes(version.value)),
    /** Voice input in the chat, so the map asks for a mic check first */
    usesMic: computed(() => version.value === 'qa' || version.value === 'teacher'),
    /** Nova's scripted lines on the map (welcome, welcome back, goodbye) and the
     *  area screens: question-asking version only. Elsewhere the map is clickable
     *  straight away and the goodbye is the completed map alone. */
    narrates: computed(() => version.value === 'qa'),
    /** Goodbye screen after Finish Exploring */
    donePath: computed(() => `${base.value}/done`),
    areaPath: (area: string) => `${base.value}/area/${area}`,
    roomPath: (area: string, room: string) => `${base.value}/area/${area}/${room}`,
    /** Teacher versions: what opens in the pop-up window, the room's chat ('teacher')
     *  or its explanation ('teacher-di') */
    teacherWindowPath: (area: string, room: string) =>
      `${base.value}/${version.value === 'teacher-di' ? 'explain' : 'chat'}/${area}/${room}`,
    /** Scripted intros are tracked per version, so testing one doesn't skip the other's */
    introKey: (key: string) => (version.value === 'qa' ? key : `${version.value}:${key}`)
  }
}
