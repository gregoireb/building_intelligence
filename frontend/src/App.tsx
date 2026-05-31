import { useEffect } from 'react'
import { createBrowserRouter, Navigate } from 'react-router-dom'

import { Layout } from './components/layout/Layout'
import { ProjectDetail } from './pages/ProjectDetail'
import { Projects } from './pages/Projects'

function AppShell(): JSX.Element {
  useEffect(() => {
    document.title = 'Building Intelligence'
  }, [])
  return <Layout />
}

export const appRouter = createBrowserRouter([
  {
    path: '/',
    element: <AppShell />,
    children: [
      { index: true, element: <Projects /> },
      { path: 'projects/:projectId', element: <ProjectDetail /> },
      { path: '*', element: <Navigate to="/" replace /> },
    ],
  },
])
