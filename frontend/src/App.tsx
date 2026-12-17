import { createBrowserRouter } from 'react-router-dom'

import { RequireAuth } from './components/auth/RequireAuth'
import { Layout } from './components/layout/Layout'
import { NotFound } from './components/layout/StatusPage'
import { AcceptInvitation } from './pages/AcceptInvitation'
import { AccountSecurity } from './pages/AccountSecurity'
import { Admin } from './pages/Admin'
import { AuthCallback } from './pages/AuthCallback'
import { Login } from './pages/Login'
import { ProjectDetail } from './pages/ProjectDetail'
import { Projects } from './pages/Projects'
import { Sessions } from './pages/Sessions'
import { ForgotPassword, ResetPassword } from './pages/ResetPassword'
import { AUTH_CALLBACK_PATH, LOGIN_PATH } from './services/auth'

// Links sent by the backend notifier: <base>/auth/accept-invitation#token=..., /auth/reset-password#token=...
export const appRouter = createBrowserRouter([
  { path: AUTH_CALLBACK_PATH, element: <AuthCallback /> },
  { path: LOGIN_PATH, element: <Login /> },
  { path: '/auth/accept-invitation', element: <AcceptInvitation /> },
  { path: '/auth/forgot-password', element: <ForgotPassword /> },
  { path: '/auth/reset-password', element: <ResetPassword /> },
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
      { path: 'account', element: <AccountSecurity /> },
      { path: 'account/sessions', element: <Sessions /> },
      { path: '*', element: <NotFound /> },
    ],
  },
])
