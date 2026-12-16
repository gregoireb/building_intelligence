# Frontend UX review (ticket #18)

Status: review of `public-main` at commit `2f4d85e`. All `file:line` references point to that commit
(paths relative to `frontend/src/` unless stated otherwise).

Related tickets: #19 design system, #20 source viewer, #88 jurisdiction and reference-date selector,
#89 confidence badges, #90 requirement x evidence matrix, #91 observation timeline.

## Summary

The owner's "feels clumsy" impression is accurate and comes from four root causes rather than from
visual polish:

1. **The product's core loop (ask -> read a sourced answer -> check the source) is broken.** Answers are
   rendered as raw Markdown, sources are hidden in a collapsed box and carry no filename, page or text,
   and nothing can be opened in context.
2. **The project workspace is a flat row of four equal tabs** (Cadastre, Files, Chat, Carbon), with the
   least-used one (Cadastre) as the default. Tabs are not in the URL, so reload or sharing a link loses
   the context. This model will not scale to the eight planned modules.
3. **Missing feedback states.** Errors are silently swallowed (chat send, file delete, project delete,
   carbon), a 404 project stays on "Loading..." and then shows a blank page, destructive actions have no
   confirmation.
4. **No design system.** Every component hand-rolls its own panel, badge, button and radius, the shell
   wraps everything in "cards inside cards", and some screens are in French.

## How this review was done

- Read every file under `frontend/src` and the backend routes it calls (`backend/api/routes/*.py`).
- Captured screenshots of the running instance with headless Chromium (Playwright), using a temporary
  demo project (2 sample PDFs + 1 sample IFC, Luxembourg address, one chat question). The demo project
  was deleted afterwards.

| # | Screen | File |
|---|--------|------|
| 1 | Projects list (desktop) | [01-projects-list.png](screenshots/01-projects-list.png) |
| 2 | Create project modal | [02-create-project-modal.png](screenshots/02-create-project-modal.png) |
| 3 | Project > Cadastre (default tab) | [03-project-cadastre.png](screenshots/03-project-cadastre.png) |
| 4 | Project > Files | [04-project-files.png](screenshots/04-project-files.png) |
| 5 | Project > Chat | [05-project-chat.png](screenshots/05-project-chat.png) |
| 6 | Project > Chat, sources expanded | [06-project-chat-sources-expanded.png](screenshots/06-project-chat-sources-expanded.png) |
| 7 | Project > Carbon | [07-project-carbon.png](screenshots/07-project-carbon.png) |
| 8 | Unknown project id (3 s after load) | [08-project-not-found.png](screenshots/08-project-not-found.png) |
| 9 | Keyboard focus on projects list | [09-keyboard-focus-projects.png](screenshots/09-keyboard-focus-projects.png) |
| 10 | Projects list (390 px mobile) | [10-mobile-projects.png](screenshots/10-mobile-projects.png) |
| 11 | Files (390 px mobile) | [11-mobile-files.png](screenshots/11-mobile-files.png) |
| 12 | Chat (390 px mobile) | [12-mobile-chat.png](screenshots/12-mobile-chat.png) |

Severity scale: **S1** blocks a core task or loses data, **S2** significant friction or misleading,
**S3** polish / consistency.

---

## 1. Pain points per screen

### 1.1 App shell (`components/layout/Layout.tsx`)

| Sev | Issue | Evidence |
|-----|-------|----------|
| S2 | Sidebar "+ New Project" only navigates to `/`; it does not open the create dialog. On the projects page it does nothing at all. | `Layout.tsx:32-38` |
| S2 | The 280 px sidebar contains a single nav item ("Projects") plus a duplicate CTA. It costs a quarter of the width and gives no orientation inside a project (no project name, no modules). | `Layout.tsx:3-5`, `:13-39`, screenshot 1 |
| S2 | On mobile the sidebar stacks above the content as a full card, pushing every screen ~220 px down. No collapsible menu. | `Layout.tsx:12`, screenshots 10-12 |
| S3 | "Card inside card": `main` is itself a `.panel`, and every child is also a `.panel`. Combined with the gray page background this produces three nested borders and wasted padding. | `Layout.tsx:40`, `index.css:28-30` |
| S3 | Layout is capped at `max-w-7xl`, so on wide screens chat, tables and the future source viewer cannot use the available width. | `Layout.tsx:12` |
| S3 | Leftover Vite boilerplate: unused `App.css`, Vite favicon. | `App.css:1-42`, `index.html:5` |

### 1.2 Projects list (`pages/Projects.tsx`)

| Sev | Issue | Evidence |
|-----|-------|----------|
| S1 | "Delete project" deletes immediately: no confirmation, no undo, no pending state, no error message. It sits right under the card's click target. | `Projects.tsx:82-90` |
| S2 | On load failure the user sees the error *and* "No projects yet. Create your first dossier." at the same time (the empty state is only gated on `!isLoading`). | `Projects.tsx:63-65`, `:95-99` |
| S2 | `retry: 10` with a growing delay means a backend outage shows "Loading projects..." for ~40 s before any error appears; the error has no Retry button. | `Projects.tsx:20-26`, `:62-65` |
| S2 | Create-project failure is silent: `createMutation.error` is never rendered, the dialog just stays open. Creation can take seconds (it runs the Geoportail enrichment synchronously) with only "Creating..." as feedback. | `Projects.tsx:28-35`, `:136-149`, `backend/api/routes/projects.py:58-89` |
| S2 | Project cards show name, description, address and a file count only. No last activity, ingestion health, building type or owner, so the list does not help choose where to work. | `Projects.tsx:69-91` |
| S3 | No search, sort or filter; grid of 2 columns does not scale beyond a dozen projects. | `Projects.tsx:67` |
| S3 | Three different labels for one concept: "Projects" (nav), "Building dossiers" (title), "+ New Project" / "New project" (two CTAs with different casing). | `Projects.tsx:50-59`, `Layout.tsx:37` |

### 1.3 Create project dialog (`pages/Projects.tsx:101-153`)

| Sev | Issue | Evidence |
|-----|-------|----------|
| S2 | Inputs have placeholders but no `<label>`; screen readers announce "edit text". | `Projects.tsx:106-126` |
| S2 | Not a `role="dialog"` / `aria-modal`, no focus moved into it, no focus trap, `Esc` and backdrop click do nothing. | `Projects.tsx:102-103` |
| S2 | Not a `<form>`: pressing Enter does not submit. | `Projects.tsx:105`, `:136-149` |
| S3 | Address is free text with no hint that it drives the cadastre enrichment (Luxembourg only); no validation or preview. | `Projects.tsx:120-126` |

### 1.4 Project workspace (`pages/ProjectDetail.tsx`)

| Sev | Issue | Evidence |
|-----|-------|----------|
| S1 | Unknown or deleted project id: stays on "Loading project..." for several seconds (default 3 retries), then renders an empty header with tabs and their own errors. No "Project not found" state. | `ProjectDetail.tsx:21-25`, `:62-69`, screenshot 8 |
| S2 | Default tab is **Cadastre**, the most passive view. The product promise is "ask your building data", yet Chat is the third tab. | `ProjectDetail.tsx:18` |
| S2 | Active tab is local state: reload, back button and shared links always land on Cadastre. Deep links (e.g. to a cited document) are impossible. | `ProjectDetail.tsx:18`, `App.tsx:13` |
| S2 | Tabs are plain buttons: no `role="tablist"`/`tab`, no `aria-selected`, no arrow-key navigation. Visually they look like pill buttons, not navigation. | `ProjectDetail.tsx:71-84` |
| S2 | Aggressive polling that never stops: file list every 4 s plus one status request **per file** every 2 s, on every tab, even when all files are terminal. With 50 files that is 25 req/s per open tab. | `ProjectDetail.tsx:27-48` |
| S3 | `refreshTick` in the query key creates a new cache entry on every upload/delete instead of invalidating. | `ProjectDetail.tsx:19`, `:28`, `:91`, `:101` |
| S3 | "Back to projects" is a tiny uppercase gray link, the only way back; there is no breadcrumb. | `ProjectDetail.tsx:58-60` |
| S3 | The project header (name, description, address) takes ~150 px and repeats on every tab; no building identity (cadastral ref, ingestion status) is summarized there. | `ProjectDetail.tsx:63-69` |

### 1.5 Chat (`components/Chat/*`)

| Sev | Issue | Evidence |
|-----|-------|----------|
| S1 | **Answers are rendered as raw Markdown.** The LLM returns headings, bold and tables; the UI shows `**`, `##` and pipe characters. This is the single most visible "clumsy" moment. | `MessageBubble.tsx:27`, screenshots 5, 6, 12 |
| S1 | **Sources are not usable**: collapsed in a `<details>`, labelled "CHUNK - SOURCE 3", with empty excerpt and "Similarity score: n/a". No filename, page or link to open the document. Root cause is partly backend: chat sources are persisted with empty `text` and no file reference. | `MessageBubble.tsx:28-37`, `SourceList.tsx:15-23`, `:35-40`, `backend/api/routes/chat.py:39-48`, screenshot 6 |
| S1 | Send errors are silent: the mutation has no `onError` and no error UI; the typed question stays in the input with no explanation. The axios timeout is 30 s, and an agent run with several tool calls can exceed it (one simple question took ~17 s on the demo). | `Chat.tsx:23-30`, `services/api.ts:18` |
| S2 | The user's question is not shown until the answer arrives (no optimistic message); during the wait only "Generating response..." is shown. No streaming, no cancel. | `Chat.tsx:23-30`, `:84-90` |
| S2 | Message list is capped at 420 px inside a page that also scrolls: double scrollbars, a long answer shows ~15 lines at a time. | `Chat.tsx:76` |
| S2 | "Clear history" deletes the whole conversation with one click, no confirmation. | `Chat.tsx:64-73` |
| S2 | Single-line `<input>`: no multi-line questions, no label, no suggested questions in the empty state. | `Chat.tsx:104-110`, `:91-93` |
| S3 | Route badge (`Route: grounded_answer`) only appears on the latest answer of the current session and disappears on reload; it is developer jargon for an inspector. | `Chat.tsx:15`, `:27`, `:81`, `MessageBubble.tsx:19-26` |
| S3 | No timestamps, no copy/export of an answer, no way to see which files were in scope. | `MessageBubble.tsx` |

### 1.6 Files (`components/FileList/*`)

| Sev | Issue | Evidence |
|-----|-------|----------|
| S1 | The file input uses `className="hidden"` (`display:none`) inside a `<label>`: the "Browse file" control cannot be reached with the keyboard, so keyboard and screen-reader users cannot upload at all. | `FileUpload.tsx:97-107` |
| S1 | File "Delete" removes the file and its chunks immediately, no confirmation, no pending state, unhandled promise rejection on error. | `FileList.tsx:33-36`, `:68-76` |
| S2 | On mobile the table is clipped (`overflow-hidden`): Date, Chunks and Delete are unreachable. | `FileList.tsx:39`, screenshot 11 |
| S2 | Only the first file of a drop or selection is processed; no multi-file upload, no queue. | `FileUpload.tsx:68`, `:78` |
| S2 | Failed ingestion shows the raw status string only; the backend `error_msg` is fetched but never displayed. | `FileList.tsx:53-63`, `types/index.ts:29` |
| S2 | Upload errors show axios messages such as "Request failed with status code 500". The status poll loop has no timeout: a stuck `processing` run spins forever. | `FileUpload.tsx:20-33`, `:58-61` |
| S3 | The drop zone has no drag-over feedback and is mostly empty space; the "progress bar" is simulated (+12 % per poll). | `FileUpload.tsx:90-108`, `:30`, `:49-56` |
| S3 | Upload polling duplicates the page-level polling in `ProjectDetail`. | `FileUpload.tsx:20-33`, `ProjectDetail.tsx:27-48` |
| S3 | Delete buttons are all named "Delete" (no file name for assistive tech); action column header is empty. | `FileList.tsx:48`, `:68-76` |
| S3 | No file preview, no "open in source viewer", no per-file chunk inspection. Ties to #20. | `FileList.tsx` |

### 1.7 Cadastre (`components/Cadastre/CadastrePanel.tsx`)

| Sev | Issue | Evidence |
|-----|-------|----------|
| S2 | UI strings in French ("Disponible", "Donnees enrichies depuis", "Adresse normalisee", "Voir le polygone GeoJSON", ...), without accents, violating the English-only rule in `CLAUDE.md`. | `CadastrePanel.tsx:26-39`, `:119`, `:135`, `:143-148`, `:155-157`, `:171` |
| S2 | No map: the parcel polygon is shown as raw GeoJSON in a `<pre>` and a vertex count ("46 vertices"), which is meaningless to an inspector. | `CadastrePanel.tsx:148`, `:168-177` |
| S3 | Coordinates printed with 9 decimals; surface as "m2" instead of "m²". | `CadastrePanel.tsx:14`, `:23` |
| S3 | No way to re-run enrichment or edit the address when status is failed/unavailable; error state has no retry. | `CadastrePanel.tsx:100-106`, `:127-137` |

### 1.8 Carbon (`components/CarbonDashboard/*`)

| Sev | Issue | Evidence |
|-----|-------|----------|
| S1 | Carbon API errors are not handled: if `/carbon` fails, the dashboard renders zeros ("Total 0.00", "Top material n/a") as if they were real results. | `CarbonDashboard.tsx:36-40`, `:61-65` |
| S2 | Empty state is in French ("Uploadez un fichier IFC ...") and offers no action (link to Files). | `CarbonDashboard.tsx:53-58` |
| S2 | Two KPIs show the same number in kg and t; values are unformatted (`56076.75`). "IFC elements analyzed" actually counts carbon rows. | `CarbonDashboard.tsx:68-83`, `:47`, screenshot 7 |
| S2 | The backend returns a `disclaimer` and per-row `factor_source`, but the UI ignores both and hardcodes its own text (with an emoji). No table view of rows, volumes or factors, so the estimate cannot be audited. | `CarbonDashboard.tsx:88-92`, `types/index.ts:92`, `:99` |
| S3 | Chart has no accessible text alternative; bar colours are assigned by sort index, so a material changes colour between projects. | `CarbonChart.tsx:21`, `:38-42` |
| S3 | Files are fetched again under a different query key (`project-files-carbon`), duplicating the workspace query. | `CarbonDashboard.tsx:31-34` |

---

## 2. Cross-cutting issues

### 2.1 Accessibility (WCAG 2.1 AA)

| Sev | Issue | Evidence |
|-----|-------|----------|
| S1 | Upload control not keyboard reachable (`display:none` input). | `FileUpload.tsx:99-106` |
| S2 | Form fields without labels (create dialog, chat input). | `Projects.tsx:106-126`, `Chat.tsx:104-110` |
| S2 | Modal without dialog semantics, focus management or `Esc`. | `Projects.tsx:101-153` |
| S2 | Tabs without ARIA tab pattern. | `ProjectDetail.tsx:71-84` |
| S2 | No live region: chat answers, upload progress and pipeline status changes are not announced. | `Chat.tsx:76-94`, `FileUpload.tsx:110-127` |
| S2 | Focus indicator relies on browser default outline; custom-styled inputs and pills have no visible `focus-visible` ring (see the thin outline in screenshot 9). | `index.css`, all components |
| S3 | Ambiguous button names ("Delete" x N, "Delete project" x N). | `FileList.tsx:75`, `Projects.tsx:89` |
| S3 | Low-contrast meta text: `text-slate-500` 11-12 px on `bg-slate-50` (e.g. similarity score, card meta) is close to the 4.5:1 limit; disabled Send button at 60 % opacity is unreadable. | `SourceList.tsx:38`, `Chat.tsx:113` |
| S3 | Links have `text-decoration: none` globally; links are distinguishable only by colour on hover. | `index.css:23-26` |
| S3 | Chart content not exposed to assistive tech (no table fallback). | `CarbonChart.tsx` |

### 2.2 Loading, error and empty states

| Screen | Loading | Error | Empty |
|--------|---------|-------|-------|
| Projects | text only, up to ~40 s due to `retry: 10` | shown, no retry, **plus** empty state at the same time | text only, no CTA |
| Project header | text | **missing** (404 shows blank header) | n/a |
| Files list | **missing** (table appears when data arrives) | **missing** | text, no CTA to upload |
| File delete / project delete | **missing** | **missing** | n/a |
| Chat history | **missing** | **missing** | text, no suggested questions |
| Chat send | "Generating response..." | **missing** | n/a |
| Cadastre | text | generic, no retry | handled |
| Carbon | text | **missing** (renders zeros) | French text, no CTA |

All loading states are plain text: no skeletons, so layout jumps when data arrives.

### 2.3 Consistency

- **No shared primitives.** Buttons are re-styled inline in every component with 4 radii (`rounded-md`,
  `rounded-lg`, `rounded-xl`, `rounded-2xl`) and 3 paddings. Badges exist twice with different palettes
  (`FileList.tsx:11-22` vs `CadastrePanel.tsx:67-78`). Panel/KPI cards are re-declared in Cadastre and Carbon.
- **Status vocabulary** differs per screen: `success/failed/processing/pending` (files, raw), `Disponible/En
  cours/Echec` (cadastre), none for chat. There is no shared status component.
- **Language**: English except Cadastre and Carbon empty state (French, without diacritics).
- **Typography**: three heading treatments for section titles (uppercase eyebrow + h2 on Projects,
  `text-lg` h3 in Chat/Cadastre, `text-base` h3 in Upload, `text-sm` h4 in Carbon chart).
- **Destructive actions**: three different styles, none with confirmation.
- **Design tokens**: only five custom colours in `tailwind.config.js`; everything else is ad-hoc slate/emerald/amber/red.

These all point to #19 (design system) as the enabler for most structural fixes.

### 2.4 Responsive

- Sidebar stacks on top of content on small screens (screenshots 10-12).
- Files table is clipped instead of scrolling or collapsing into cards (screenshot 11).
- Tabs wrap onto two lines at 390 px (screenshot 11).
- Chat: 420 px inner scroll area inside a scrolling page; on mobile the composer is below the fold.
- Inspectors on site will use tablets: there is no tablet-specific layout (e.g. source viewer as a
  bottom sheet).

---

## 3. Proposed information architecture

### 3.1 Principles

1. **Project = workspace, modules = verbs.** A project (one building or asset) is the unit of work. Inside
   it, each module (Ask, Files, Carbon, Verification, Inspection, Energy & Renovation, Vision, Certification)
   is a route, not a tab state.
2. **Evidence is always one click away.** A shared, right-hand **Source viewer** (#20) opens any citation
   (PDF page, IFC element, dataset record) from any module, without leaving the current screen.
3. **The assistant is everywhere, not a tab.** A dockable Ask panel can be opened from every module with
   the module's context; the full-page Ask view remains for long sessions.
4. **Context is explicit.** The project header always shows the building identity, the jurisdiction and
   reference date (#88), and the data coverage/ingestion health.
5. **Roles shape the navigation, not separate apps.** The same IA, with modules and actions shown or
   hidden by role.

### 3.2 Navigation map

```mermaid
flowchart TD
    Shell[App shell: top bar + left rail] --> Portfolio[Portfolio / Projects]
    Shell --> Admin[Tenant admin: users, roles, settings]
    Portfolio --> Project[Project workspace /projects/:id]
    Project --> Overview[Overview]
    Project --> Ask[Ask - chat]
    Project --> Files[Files and data sources]
    Project --> Carbon[Carbon]
    Project --> Verification[Verification - requirement x evidence #90]
    Project --> Inspection[Inspection - observations, timeline #91]
    Project --> Energy[Energy and Renovation]
    Project --> Vision[Vision]
    Project --> Certification[Certification]
    Project --> Settings[Project settings and members]
    Ask -.cites.-> Viewer[(Source viewer #20)]
    Verification -.cites.-> Viewer
    Inspection -.cites.-> Viewer
    Carbon -.cites.-> Viewer
    Files -.opens.-> Viewer
```

### 3.3 Routes

```
/                                   -> redirect to /projects
/projects                           Portfolio (list / map)
/projects/:id                       -> redirect to /projects/:id/overview
/projects/:id/overview              Building identity (cadastre), coverage, key findings, timeline preview
/projects/:id/ask[/:threadId]       Full-page assistant (threads later)
/projects/:id/files                 Files and data sources, ingestion status
/projects/:id/carbon                Carbon (A1-A3), table + chart
/projects/:id/verification          Requirement x evidence matrix (#90)
/projects/:id/inspection            Observations, timeline (#91), defects by taxonomy
/projects/:id/energy | vision | certification
/projects/:id/settings              Members, roles, jurisdiction defaults
/admin                              Tenant admin

Query params shared by all project routes:
  ?source=<file_id>:<page|element>  opens the Source viewer on that evidence (#20)
  ?jurisdiction=LU&refDate=2026-12-01  (#88, persisted per project)
```

Cadastre stops being a tab: it becomes the "Building identity" card of Overview (with a map), and its
raw GeoJSON moves behind an "Export" menu.

### 3.4 Roles x modules

| Module / action | Tenant admin | Project manager | Inspector | Reviewer | Viewer | Auditor |
|-----------------|:-:|:-:|:-:|:-:|:-:|:-:|
| Portfolio, create/delete project | ✓ | ✓ create | – | – | – | – |
| Overview, Ask, Source viewer | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ read-only |
| Files: upload / delete | ✓ | ✓ / ✓ | ✓ / own | – | – | – |
| Inspection: record observations | – | ✓ | ✓ | comment | read | read |
| Verification: set verdicts | – | ✓ | propose | ✓ approve | read | read |
| Carbon / Energy / Certification | ✓ | ✓ | read | ✓ | read | read |
| Activity log / export evidence pack | ✓ | ✓ | – | ✓ | – | ✓ |
| Members and settings | ✓ | ✓ project | – | – | – | – |

Navigation hides modules a role cannot open; actions a role cannot perform are hidden (not disabled)
except where seeing them explains the workflow (e.g. "Awaiting reviewer approval").

### 3.5 Wireframes (low fidelity)

**App shell + Portfolio**

```
+--------------------------------------------------------------------------------------+
| [BI] Building Intelligence   [ Tenant v ]     [ Search projects, files...  ]  [?] [GB v]|
+------+-------------------------------------------------------------------------------+
| [P]  | Projects                                        [ List | Map ]   [+ New project] |
| Proj | [ Search ]  [ Status v ] [ Jurisdiction v ] [ Sort: last activity v ]          |
|      | +----------------------------------------------------------------------------+ |
| [A]  | | Name               Address            Files  Ingestion   Last activity  ... | |
| Admin| | Residence Acacias  2 Rue de la Cong.   3     ● ready     2 h ago        ... | |
|      | | Office block B     12 Av. de la Gare  14     ◐ 2 pending yesterday      ... | |
|      | +----------------------------------------------------------------------------+ |
+------+-------------------------------------------------------------------------------+
  Left rail collapses to icons; on mobile it becomes a bottom bar / hamburger.
```

**Project workspace (desktop, source viewer open)**

```
+--------------------------------------------------------------------------------------+
| [BI]  Projects / Residence Les Acacias             LU | Ref. date 2026-12-01 v  [GB v]|
|       2 Rue de la Congregation · Parcel 075F00520002438 · ● 3/3 files ready  [Ask ✦] |
+-----------+-----------------------------------------------+--------------------------+
| Overview  |  Ask                                          | Source viewer       [x]  |
| Ask       |  ------------------------------------------   | inspection_report_1.pdf  |
| Files   3 |  You: What defects were reported?             | p. 2 of 4   [< >] [open] |
| Carbon    |                                               | +----------------------+ |
| Verific.  |  Assistant                        [High ●]    | |  ...vertical cracks  | |
| Inspection|  Level 2 facade: vertical cracks 0.3-0.8 mm   | |  ██████ highlighted  | |
| Energy    |  [1] [2]                                      | |  0.3 mm to 0.8 mm... | |
| Vision    |  Level 3 slab: spalling, rebar corrosion [3]  | +----------------------+ |
| Certif.   |  | Location | Defect | Status |  (rendered)   | Cited in: answer #12     |
| --------- |  Sources: [1 report_1.pdf p2] [2 IFC Slab L3] | Other mentions (3)  v    |
| Settings  |  ------------------------------------------   |                          |
|           |  [ Ask about this building...        ] [Send] |                          |
+-----------+-----------------------------------------------+--------------------------+
  Module nav = routes. Viewer is a resizable right pane, shared by all modules (#20).
  Confidence badge per answer/claim (#89). Jurisdiction + reference date in header (#88).
```

**Overview (replaces the Cadastre tab as landing page)**

```
+-----------------------------------------------+---------------------------------------+
| Building identity                             | Data coverage                         |
| [ mini map with parcel polygon ]              | PDF reports   2  ● ready              |
| Cadastral ref 075F00520002438 · 1,477.7 m²    | IFC models    1  ● ready              |
| Address (normalized) · Source: Geoportail LU  | Open data     ● cadastre             |
| [Export v: KML, GeoJSON]                      | [Upload files]                        |
+-----------------------------------------------+---------------------------------------+
| Key findings (from latest inspection)                       | Quick ask               |
| ● Facade cracks L2 (crack)       [High] [source]            | [ Ask...          ]     |
| ● Slab spalling L3 (spalling)    [Med]  [source]            | Suggested:              |
| ● Basement moisture B1 (moisture)[Med]  [source]            | - Open defects by level |
+-------------------------------------------------------------+ - Carbon hotspots      |
| Observation timeline (#91)  2026-05 ●──────● 2028-06        |                         |
+-------------------------------------------------------------+-------------------------+
```

**Mobile / tablet on site**

```
+------------------------------+
| ☰  Residence Acacias   [Ask] |
| LU · 2026-12-01 · ● ready    |
+------------------------------+
| Assistant answer ...         |
| [1 report_1.pdf p2]  <- tap  |
+------------------------------+
| ┌ Source viewer (sheet) ───┐ |
| │ report_1.pdf p.2         │ |
| │ ...highlighted excerpt...│ |
| └──────────────────────────┘ |
+------------------------------+
| [Overview][Ask][Files][More] |   <- bottom nav, max 4 + More
+------------------------------+
```

### 3.6 Where things live

- **Chat**: `/projects/:id/ask` full page, plus a global "Ask" button in the project header that opens a
  docked panel with the current module as context (e.g. "Ask about Carbon").
- **Sources**: one shared `SourceViewer` pane driven by the `?source=` query param, so any citation chip
  in any module is a link and the back button closes it.
- **Files**: a module of its own (data sources and ingestion), plus a compact "Data coverage" card on
  Overview. Ingestion status is summarized in the project header.
- **Modules**: each future module is a route with the same skeleton (module header, filters, content,
  optional evidence pane). Not-yet-available modules are hidden, not shown as disabled tabs.
- **Context controls**: jurisdiction and reference date (#88) live in the project header and apply to
  every module that evaluates requirements (Verification, Certification, Energy).

---

## 4. Follow-up tasks (ticket-sized, prioritized)

Legend: **Dep #19** means best done after the design system primitives land; otherwise independent.

### 4.1 Quick wins (each < 1 day, no IA change)

| ID | Task | Sev fixed | Dep |
|----|------|-----------|-----|
| QW-1 | Translate Cadastre and Carbon strings to English; `m²`; round coordinates to 6 decimals. | S2 | – (done in this branch) |
| QW-2 | Add missing error states: project not found, chat send failure, carbon load failure, files load failure; avoid empty state on error. | S1 | – (done in this branch) |
| QW-3 | Accessibility fixes: labelled inputs, dialog semantics + `Esc` + submit on Enter, keyboard-reachable upload input, named delete buttons, scrollable files table. | S1/S2 | – (done in this branch) |
| QW-4 | Render chat answers as Markdown (`react-markdown` + `remark-gfm`, sanitized), including tables. | S1 | – |
| QW-5 | Confirmation for destructive actions (delete project, delete file, clear chat) with pending/error feedback. | S1 | #19 for the dialog primitive (can start with native `confirm`) |
| QW-6 | Sync the active project tab with the URL (`/projects/:id/:tab`) and default to Chat. | S2 | – |
| QW-7 | Stop polling when all files are terminal; replace N status calls with one list endpoint (backend: include latest run status/chunk count/error in `GET /files`). | S2 | backend |
| QW-8 | Show `error_msg` for failed files; map axios errors to user messages via one helper in `services/api.ts`. | S2 | – |
| QW-9 | Fix sidebar "+ New Project" (open dialog via `?new=1`) or remove the duplicate CTA. | S2 | – |
| QW-10 | Carbon: format numbers (`Intl.NumberFormat`), drop duplicate kg/t KPI, use backend `disclaimer`, add a rows table with volume and `factor_source`. | S2 | – |
| QW-11 | Projects: reduce `retry` to 2 with a Retry button; show last activity and ingestion health on cards (needs backend fields). | S2 | backend for new fields |
| QW-12 | Chat: optimistic user message, multi-line composer (Enter to send, Shift+Enter newline), suggested questions in empty state, increase timeout for `/chat`. | S2 | – |
| QW-13 | Remove Vite leftovers (`App.css`, favicon), add product favicon. | S3 | – |

### 4.2 Structural (multi-day, need design)

| ID | Task | Depends on |
|----|------|------------|
| ST-1 | Adopt design system (#19): tokens (colour, radius, spacing, type scale), primitives (Button, Input, Dialog, Tabs, Badge/StatusBadge, Table, Card, Skeleton, Toast, EmptyState). Replace ad-hoc classes. | #19 |
| ST-2 | New app shell: top bar + collapsible left rail, breadcrumbs, responsive (bottom nav on mobile), full-width layout, no nested panels. | ST-1 |
| ST-3 | Project workspace with routed modules (`/projects/:id/<module>`), project header with building identity and ingestion health. | ST-2 |
| ST-4 | Overview page: building identity with parcel map (e.g. MapLibre + GeoJSON), data coverage, key findings, timeline preview; Cadastre tab removed. | ST-3, #91 for timeline |
| ST-5 | Backend: enrich chat sources (file id, filename, page/element GUID, excerpt text, score) and persist them; expose a `GET /files/{id}/content` or page render endpoint. | backend, prerequisite for ST-6 |
| ST-6 | Source viewer (#20): shared right pane / bottom sheet, PDF page with highlight, IFC element properties, opened via `?source=`; citation chips in answers. | ST-3, ST-5, #20 |
| ST-7 | Docked Ask panel available from any module, with module context passed to the backend. | ST-3, ST-6 |
| ST-8 | Confidence badges (#89) on answers and findings, with an explanation popover. | ST-1, ST-5, #89 |
| ST-9 | Jurisdiction and reference-date selector (#88) in the project header, persisted per project. | ST-3, #88 |
| ST-10 | Verification module: requirement x evidence matrix (#90) using Source viewer for evidence cells. | ST-6, ST-9, #90 |
| ST-11 | Inspection module with observation timeline (#91) and defect taxonomy filters. | ST-3, ST-6, #91 |
| ST-12 | Role-aware navigation and actions (route guards + `can()` helper fed by a `/me` endpoint). | backend auth, ST-3 |
| ST-13 | Portfolio upgrade: table/map toggle, search, filters, sort by activity. | ST-1, backend fields |
| ST-14 | Accessibility baseline in CI: `eslint-plugin-jsx-a11y` + Playwright `axe` smoke test on main routes. | – |

### 4.3 Suggested order

1. QW-4, QW-5, QW-6, QW-8 (biggest perceived improvement, independent of #19).
2. ST-1 (#19) and ST-14 in parallel.
3. ST-2, ST-3 (shell and routed workspace), then ST-4.
4. ST-5 then ST-6 (#20) - unlocks ST-7, ST-8, ST-10, ST-11.
5. ST-9 (#88), ST-12 (roles) as the module set grows.

---

## 5. Fixed in this branch

The following quick wins were implemented in separate commits on `docs/frontend-ux-review` and checked
with `npm run build` and `npm run lint`:

- QW-1 English-only Cadastre and Carbon strings.
- QW-2 Missing error states (project not found, chat send, carbon, files, projects list).
- QW-3 Accessibility: labelled dialog form, keyboard-reachable upload, named delete buttons, scrollable
  files table.
