import { createRouter, createWebHistory } from 'vue-router'
import Home from './views/Home.vue'
import ImageSelection from './components/ImageSelection.vue'
import MapView from './views/MapView.vue'
import AreaView from './views/AreaView.vue'
import PhenomenonView from './views/PhenomenonView.vue'
import ExplanationView from './views/ExplanationView.vue'
import TeacherRoomView from './views/TeacherRoomView.vue'
import TeacherChatView from './views/TeacherChatView.vue'
import TeacherExplanationView from './views/TeacherExplanationView.vue'
import { activityEndedAt, fetchFinishedAreas } from './utils/session'
import { mapPathFor, type AppVersion } from './utils/appVersion'
import type { Area } from './constants/phenomena'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    // Question-asking with AI version
    {
      path: '/',
      name: 'Map',
      component: MapView
    },
    {
      path: '/area/:area',
      name: 'Area',
      component: AreaView
    },
    // Where Finish Exploring ends the activity (in every version): the map with
    // Nova's goodbye, nothing clickable
    {
      path: '/done',
      name: 'Done',
      component: MapView,
      meta: { ended: true }
    },
    {
      path: '/area/:area/:phenomenon',
      name: 'Phenomenon',
      component: PhenomenonView,
      meta: { help: true }
    },
    // Direct instruction with AI version: same map and room selection, then Nova
    // explains the phenomenon instead of the question-asking chat
    {
      path: '/direct',
      name: 'DirectMap',
      component: MapView,
      meta: { version: 'direct' }
    },
    {
      path: '/direct/area/:area',
      name: 'DirectArea',
      component: AreaView,
      meta: { version: 'direct' }
    },
    {
      path: '/direct/done',
      name: 'DirectDone',
      component: MapView,
      meta: { version: 'direct', ended: true }
    },
    {
      path: '/direct/area/:area/:phenomenon',
      name: 'DirectExplanation',
      component: ExplanationView,
      meta: { version: 'direct', help: true }
    },
    // Teacher version: the question-asking chat, but Nova's replies aren't spoken
    // and the teacher can edit the transcribed voice input before sending it. Same
    // map and room selection as the other versions; a room's picture fills the tab
    // shared on screen, its chat opens in a pop-up window (utils/teacherTabs.ts)
    {
      path: '/teacher',
      name: 'TeacherMap',
      component: MapView,
      meta: { version: 'teacher' }
    },
    {
      path: '/teacher/area/:area',
      name: 'TeacherArea',
      component: AreaView,
      meta: { version: 'teacher' }
    },
    {
      path: '/teacher/done',
      name: 'TeacherDone',
      component: MapView,
      meta: { version: 'teacher', ended: true }
    },
    {
      path: '/teacher/area/:area/:phenomenon',
      name: 'TeacherRoom',
      component: TeacherRoomView,
      meta: { version: 'teacher', help: true }
    },
    {
      path: '/teacher/chat/:area/:phenomenon',
      name: 'TeacherChat',
      component: TeacherChatView,
      meta: { version: 'teacher' }
    },
    // Teacher direct-instruction version: laid out like /teacher (same map, room
    // selection and shared picture tab, no Nova, no voice), but the pop-up window shows
    // the explanation bullet by bullet for the teacher to read aloud, with no chat
    {
      path: '/teacher-di',
      name: 'TeacherDiMap',
      component: MapView,
      meta: { version: 'teacher-di' }
    },
    {
      path: '/teacher-di/area/:area',
      name: 'TeacherDiArea',
      component: AreaView,
      meta: { version: 'teacher-di' }
    },
    {
      path: '/teacher-di/done',
      name: 'TeacherDiDone',
      component: MapView,
      meta: { version: 'teacher-di', ended: true }
    },
    {
      path: '/teacher-di/area/:area/:phenomenon',
      name: 'TeacherDiRoom',
      component: TeacherRoomView,
      meta: { version: 'teacher-di', help: true }
    },
    {
      path: '/teacher-di/explain/:area/:phenomenon',
      name: 'TeacherDiExplanation',
      component: TeacherExplanationView,
      meta: { version: 'teacher-di' }
    },
    // Previous three-picture flow, kept for now
    {
      path: '/legacy',
      name: 'ImageSelection',
      component: ImageSelection
    },
    {
      path: '/chat',
      name: 'Chat',
      component: Home
    }
  ]
})

// After Finish Exploring the child stays on the goodbye screen
router.beforeEach(to => {
  const end = activityEndedAt()
  return end && to.path !== end ? end : true
})

// A finished area stays closed in later sessions: its room selection and rooms
// lead back to the map, where it shows as completed (only the map's hitboxes
// hid it before, so a typed URL or browser back could still open it)
router.beforeEach(async to => {
  const area = to.params.area
  if (typeof area !== 'string') return true
  const version = (to.meta.version as AppVersion | undefined) ?? 'qa'
  const finished = await fetchFinishedAreas(version)
  return finished?.includes(area as Area) ? mapPathFor(version) : true
})

export default router
