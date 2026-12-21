<script setup lang="ts">
import { RouterView, useRoute } from 'vue-router'
import HelpButton from './components/HelpButton.vue'

const route = useRoute()
</script>

<template>
  <RouterView />
  <!-- Only on the room (phenomenon) screens of every version: routes marked help: true
       (not the teacher's pop-up windows) -->
  <HelpButton v-if="route.meta.help === true" />
</template>

<style>
* {
  margin: 0;
  padding: 0;
  box-sizing: border-box;
}

body {
  font-family: system-ui, sans-serif;
  overflow: hidden;
  background: #ffffff;
}
</style>
