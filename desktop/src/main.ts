import { createApp } from 'vue'
import App from './App.vue'
import './style.css'
import './axis.css'

if (window.axis) {
  const root = document.documentElement
  root.classList.add('axis-desktop')
  root.classList.toggle('axis-mac', window.axis.platform === 'mac')
  const system = window.matchMedia('(prefers-color-scheme: dark)')
  root.dataset.axisTheme = system.matches ? 'dark' : 'light'
  window.axis.preferences.onTheme(theme => { root.dataset.axisTheme = theme })
}

document.addEventListener('dragover', event => {
  if (event.dataTransfer?.types.includes('Files')) event.preventDefault()
})
document.addEventListener('drop', event => {
  if (event.dataTransfer?.types.includes('Files')) event.preventDefault()
})

createApp(App).mount('#app')
