import { createBrowserRouter, Navigate } from 'react-router-dom'

import { Layout } from './components/layout/Layout'
import { ProjectDetail } from './pages/ProjectDetail'
import { Projects } from './pages/Projects'

export const appRouter = createBrowserRouter([
  {
    path: '/',
    element: <Layout />,
    children: [
      { index: true, element: <Projects /> },
      { path: 'projects/:projectId', element: <ProjectDetail /> },
      { path: '*', element: <Navigate to="/" replace /> },
    ],
  },
])
