import { useId, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'

import { ACCESS_QUERY_KEY, useAccess, useCan } from '../../hooks/useAccess'
import {
  addProjectMember,
  getErrorMessage,
  getProjectMembers,
  getTenantUsers,
  removeProjectMember,
  updateProjectMember,
} from '../../services/api'
import { PROJECT_ROLES, projectRoleLabel, tenantRoleLabel } from '../../services/permissions'
import type { ProjectMember, ProjectMemberCreate, ProjectRole } from '../../types'
import { TENANT_USERS_QUERY_KEY } from '../Admin/TenantUsers'

interface ProjectMembersProps {
  projectId: number
}

function memberName(member: { display_name?: string | null; email?: string | null; user_id: string }): string {
  return member.display_name || member.email || member.user_id
}

/** Project members and roles; managing them needs projects.manage_members. */
export function ProjectMembers({ projectId }: ProjectMembersProps): JSX.Element {
  const queryClient = useQueryClient()
  const can = useCan()
  const myId = useAccess().data?.user_id
  const canManage = can('projects.manage_members', { projectId })
  const membersKey = ['project-members', projectId]

  const membersQuery = useQuery({ queryKey: membersKey, queryFn: () => getProjectMembers(projectId) })

  function refresh(): void {
    void queryClient.invalidateQueries({ queryKey: membersKey })
    void queryClient.invalidateQueries({ queryKey: ACCESS_QUERY_KEY })
  }

  const updateMutation = useMutation({
    mutationFn: ({ userId, role }: { userId: string; role: ProjectRole }) => updateProjectMember(projectId, userId, role),
    onSuccess: refresh,
  })
  const removeMutation = useMutation({
    mutationFn: (userId: string) => removeProjectMember(projectId, userId),
    onSuccess: refresh,
  })

  const members = membersQuery.data ?? []
  const actionError = updateMutation.error ?? removeMutation.error

  return (
    <section className="space-y-4" aria-labelledby="members-title">
      <div>
        <h3 id="members-title" className="text-lg font-semibold text-ink">
          Members
        </h3>
        <p className="text-sm text-slate-600">
          Tenant admins and auditors see every project without being listed here.
        </p>
      </div>

      {canManage && <AddMemberForm projectId={projectId} members={members} onAdded={refresh} />}

      {membersQuery.isLoading && <p className="text-sm text-slate-600">Loading members...</p>}
      {membersQuery.isError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          Unable to load members. {getErrorMessage(membersQuery.error)}
        </p>
      )}
      {actionError && (
        <p role="alert" className="text-sm font-medium text-red-600">
          {getErrorMessage(actionError)}
        </p>
      )}

      {membersQuery.isSuccess && members.length === 0 && (
        <p className="panel p-4 text-sm text-slate-600">Nobody has a role on this project yet.</p>
      )}
      {members.length > 0 && (
        <div className="panel overflow-x-auto">
          <table className="min-w-full divide-y divide-slate-200 text-sm">
            <thead className="bg-slate-50">
              <tr className="text-left text-xs uppercase tracking-wide text-slate-500">
                <th className="px-4 py-3">Member</th>
                <th className="px-4 py-3">Project role</th>
                <th className="px-4 py-3">Tenant role</th>
                <th className="px-4 py-3">Status</th>
                {canManage && (
                  <th className="px-4 py-3">
                    <span className="sr-only">Actions</span>
                  </th>
                )}
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 bg-white text-slate-700">
              {members.map((member) => (
                <MemberRow
                  key={member.user_id}
                  member={member}
                  isMe={member.user_id === myId}
                  canManage={canManage}
                  busy={updateMutation.isPending || removeMutation.isPending}
                  onRoleChange={(role) => updateMutation.mutate({ userId: member.user_id, role })}
                  onRemove={() => {
                    if (window.confirm(`Remove ${memberName(member)} from this project?`)) {
                      removeMutation.mutate(member.user_id)
                    }
                  }}
                />
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}

interface MemberRowProps {
  member: ProjectMember
  isMe: boolean
  canManage: boolean
  busy: boolean
  onRoleChange: (role: ProjectRole) => void
  onRemove: () => void
}

function MemberRow({ member, isMe, canManage, busy, onRoleChange, onRemove }: MemberRowProps): JSX.Element {
  const name = memberName(member)
  return (
    <tr>
      <td className="px-4 py-3">
        <p className="font-medium text-ink">
          {name}
          {isMe && <span className="ml-1 text-xs font-normal text-slate-500">(you)</span>}
        </p>
        {member.display_name && member.email && <p className="text-xs text-slate-500">{member.email}</p>}
      </td>
      <td className="px-4 py-3">
        {canManage ? (
          <select
            aria-label={`Project role of ${name}`}
            value={member.project_role}
            disabled={busy}
            onChange={(event) => onRoleChange(event.target.value as ProjectRole)}
            className="rounded-lg border border-slate-200 bg-white px-2 py-1 text-sm"
          >
            {PROJECT_ROLES.map((role) => (
              <option key={role} value={role}>
                {projectRoleLabel(role)}
              </option>
            ))}
          </select>
        ) : (
          projectRoleLabel(member.project_role)
        )}
      </td>
      <td className="px-4 py-3">{tenantRoleLabel(member.tenant_role)}</td>
      <td className="px-4 py-3 capitalize">{member.status}</td>
      {canManage && (
        <td className="px-4 py-3 text-right">
          <button
            type="button"
            disabled={busy}
            onClick={onRemove}
            aria-label={`Remove ${name} from the project`}
            className="rounded-md border border-slate-200 px-2 py-1 text-xs font-semibold text-slate-600 hover:border-red-200 hover:text-red-700"
          >
            Remove
          </button>
        </td>
      )}
    </tr>
  )
}

interface AddMemberFormProps {
  projectId: number
  members: ProjectMember[]
  onAdded: () => void
}

/** Tenant admins pick from the tenant's users; project managers type a member's email. */
function AddMemberForm({ projectId, members, onAdded }: AddMemberFormProps): JSX.Element {
  const can = useCan()
  const canListUsers = can('tenant.manage_users')
  const ids = { who: useId(), role: useId() }
  const [who, setWho] = useState('')
  const [role, setRole] = useState<ProjectRole>('viewer')

  const usersQuery = useQuery({ queryKey: TENANT_USERS_QUERY_KEY, queryFn: getTenantUsers, enabled: canListUsers })
  const candidates = (usersQuery.data ?? []).filter(
    (user) => user.status === 'active' && !members.some((member) => member.user_id === user.user_id),
  )

  const addMutation = useMutation({
    mutationFn: (payload: ProjectMemberCreate) => addProjectMember(projectId, payload),
    onSuccess: () => {
      setWho('')
      onAdded()
    },
  })

  return (
    <form
      className="panel flex flex-wrap items-end gap-3 p-4"
      aria-label="Add a member"
      onSubmit={(event) => {
        event.preventDefault()
        const value = who.trim()
        if (!value || addMutation.isPending) return
        addMutation.mutate(canListUsers ? { user_id: value, project_role: role } : { email: value, project_role: role })
      }}
    >
      <div className="min-w-[16rem] flex-1">
        <label htmlFor={ids.who} className="block text-sm font-medium text-slate-700">
          {canListUsers ? 'Tenant member' : 'Member email'}
        </label>
        {canListUsers ? (
          <select
            id={ids.who}
            value={who}
            onChange={(event) => setWho(event.target.value)}
            className="mt-1 w-full rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm"
          >
            <option value="">{usersQuery.isLoading ? 'Loading users...' : 'Select a user'}</option>
            {candidates.map((user) => (
              <option key={user.user_id} value={user.user_id}>
                {memberName(user)}
                {user.display_name && user.email ? ` (${user.email})` : ''}
              </option>
            ))}
          </select>
        ) : (
          <input
            id={ids.who}
            type="email"
            value={who}
            onChange={(event) => setWho(event.target.value)}
            placeholder="name@company.com"
            aria-describedby={`${ids.who}-hint`}
            className="mt-1 w-full rounded-lg border border-slate-200 px-3 py-2 text-sm"
          />
        )}
        {!canListUsers && (
          <p id={`${ids.who}-hint`} className="mt-1 text-xs text-slate-500">
            The person must have signed in to this tenant at least once.
          </p>
        )}
      </div>
      <div>
        <label htmlFor={ids.role} className="block text-sm font-medium text-slate-700">
          Role
        </label>
        <select
          id={ids.role}
          value={role}
          onChange={(event) => setRole(event.target.value as ProjectRole)}
          className="mt-1 rounded-lg border border-slate-200 bg-white px-3 py-2 text-sm"
        >
          {PROJECT_ROLES.map((value) => (
            <option key={value} value={value}>
              {projectRoleLabel(value)}
            </option>
          ))}
        </select>
      </div>
      <button
        type="submit"
        disabled={!who.trim() || addMutation.isPending}
        className="rounded-lg bg-accent px-4 py-2 text-sm font-semibold text-white disabled:opacity-60"
      >
        {addMutation.isPending ? 'Adding...' : 'Add member'}
      </button>
      {addMutation.isError && (
        <p role="alert" className="w-full text-sm font-medium text-red-600">
          Unable to add the member. {getErrorMessage(addMutation.error)}
        </p>
      )}
    </form>
  )
}
