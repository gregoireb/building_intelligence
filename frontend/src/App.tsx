import { createBrowserRouter, Navigate } from 'react-router-dom'

import { Layout } from './components/layout/Layout'

function ProjectsPage(): JSX.Element {
  return (
    <section>
      <h2 className="text-2xl font-semibold text-ink">Projects</h2>
      <p className="mt-2 text-sm text-slate-600">
        Project list and creation flow will be implemented in the next ticket.
      </p>
    </section>
  )
}

function ChatPage(): JSX.Element {
  return (
    <section>
      <h2 className="text-2xl font-semibold text-ink">Chat</h2>
      <p className="mt-2 text-sm text-slate-600">
        Ask questions about inspection reports, IFC elements, and carbon context.
      </p>
    </section>
  )
}

function CarbonPage(): JSX.Element {
  return (
    <section>
      <h2 className="text-2xl font-semibold text-ink">Carbon</h2>
      <p className="mt-2 text-sm text-slate-600">
        CSRD-oriented embodied carbon summaries will appear here.
      </p>
    </section>
  )
}

export const appRouter = createBrowserRouter([
  {
    path: '/',
    element: <Layout />,
    children: [
      { index: true, element: <ProjectsPage /> },
      { path: 'chat', element: <ChatPage /> },
      { path: 'carbon', element: <CarbonPage /> },
      { path: '*', element: <Navigate to="/" replace /> },
    ],
  },
])
