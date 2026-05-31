# Change Request — Frontend Bugs and SECO Branding

## Motivation
Four functional bugs and missing brand alignment must be fixed before demo.

## Required Changes

1. Browser tab title  
Replace default Vite title with `Building Intelligence`.

```html
<!-- frontend/index.html -->
<title>Building Intelligence</title>
```

Also set on app mount:

```typescript
useEffect(() => {
  document.title = "Building Intelligence"
}, [])
```

2. Sidebar navigation scope  
`Chat` and `Carbon` are project tabs, not top-level pages. Sidebar must keep only:
- `Projects`
- `+ New Project`

3. Chat assistant response visibility  
Verify assistant responses are rendered:
- `MessageBubble` handles `role === "assistant"`.
- `ChatResponse.answer` maps to displayed assistant message content.
- History refetch after `POST /chat` includes assistant message.

4. SECO visual alignment  
Adapt colors and typography to SECO style:
- Primary: deep green (`~#006B54`)
- Background: white/light grey (`#F5F5F5`)
- Typography: clean sans-serif (Inter/system)

Apply to:
- global styles / Tailwind config
- sidebar background + active state
- primary buttons
- active tab state

## Notes
- DB initialization and lifecycle setup are tracked in `CR-03-sqlite-persistence-docker-volume.md` to avoid duplication.

## Acceptance Criteria

- Browser tab title is `Building Intelligence`.
- Sidebar contains only `Projects` and `+ New Project`.
- Sending a message shows assistant response.
- Assistant bubble is visually distinct from user bubble.
- SECO green applied to primary actions.
- App loads without console errors after theme changes.
