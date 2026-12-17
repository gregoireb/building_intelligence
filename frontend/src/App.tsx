import { createBrowserRouter } from 'react-router-dom'

import { RequireAuth } from './components/auth/RequireAuth'
import { Layout } from './components/layout/Layout'
import { NotFound } from './components/layout/StatusPage'
import { Admin } from './pages/Admin'
import { AuthCallback } from './pages/AuthCallback'
import { ProjectDetail } from './pages/ProjectDetail'
import { Projects } from './pages/Projects'
import { Sessions } from './pages/Sessions'
import { AUTH_CALLBACK_PATH } from './services/auth'

export const appRouter = createBrowserRouter([
  { path: AUTH_CALLBACK_PATH, element: <AuthCallback /> },
  {
    path: '/',
    element: (
      <RequireAuth>
        <Layout />
      </RequireAuth>
    ),
    children: [
      { index: true, element: <Projects /> },
      { path: 'projects/:projectId', element: <ProjectDetail /> },
      { path: 'admin/:section?', element: <Admin /> },
      { path: 'account/sessions', element: <Sessions /> },
      { path: '*', element: <NotFound /> },
    ],
  },
])
