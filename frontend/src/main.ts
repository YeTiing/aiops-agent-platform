import { createApp } from 'vue'
import { createPinia } from 'pinia'
import { createRouter, createWebHistory } from 'vue-router'

import App from './App.vue'
import './style.css'

import IncidentList from './views/IncidentList.vue'
import IncidentDetail from './views/IncidentDetail.vue'
import Approval from './views/Approval.vue'
import ChatView from './views/ChatView.vue'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    { path: '/', redirect: '/incidents' },
    { path: '/incidents', name: 'incidents', component: IncidentList },
    { path: '/incidents/:id', name: 'incident-detail', component: IncidentDetail, props: true },
    { path: '/approvals', name: 'approvals', component: Approval },
    { path: '/chat', name: 'chat', component: ChatView },
  ],
})

createApp(App).use(createPinia()).use(router).mount('#app')
