// The plan tab is opt-in per loaded session. Never reuse a snapshot after a write.
window.createReminderPlans = function ({ t, readApi, writeApi, actionsDisabled, mutationBusy,
    loadedSessionId, fetchReminders, fetchSessions }) {
    const state = Vue.ref({
        enabled: false, active: false, pending: false, error: '', snapshot: '',
        groups: [], available: [], expanded: '', draft: null, notice: '', zone: ''
    })
    let generation = 0
    const reset = () => {
        generation++
        Object.assign(state.value, { enabled: false, active: false, pending: false,
            error: '', snapshot: '', groups: [], available: [], expanded: '', draft: null, notice: '', zone: '' })
    }
    const ready = () => state.value.active && !actionsDisabled.value && !state.value.pending
        && !!state.value.snapshot && !state.value.error
    const sameOwner = (a, b) => a.owner_type === b.owner_type && a.owner_id === b.owner_id
    const ownerName = item => (item.owner_type === 'bot' ? 'AI' : t('planPerson')) + ' · ' + item.owner_id
    const groupById = id => state.value.groups.find(p => p.plan_id === id)
    const validOwner = o => o && ['user', 'bot'].includes(o.owner_type) && typeof o.owner_id === 'string' && o.owner_id
    const validTask = o => o && typeof o.job_id === 'string' && o.job_id && typeof o.content === 'string'
    const load = async () => {
        const s = state.value
        const sid = loadedSessionId.value
        if (!sid || !s.enabled || !s.active) return
        const seq = ++generation
        const current = () => generation === seq && sid === loadedSessionId.value
        Object.assign(s, { pending: true, error: '', snapshot: '', draft: null, groups: [], available: [], notice: '' })
        try {
            const body = await readApi('plans/' + encodeURIComponent(sid), { _t: Date.now() })
            if (!current()) return
            if (body?.status !== 'ok' || typeof body.snapshot !== 'string' || !body.snapshot
                || !Array.isArray(body.available) || !body.available.every(o => validTask(o) && validOwner(o))
                || !Array.isArray(body.data) || !body.data.every(p => validOwner(p) && p.plan_id && typeof p.title === 'string'
                    && Number.isSafeInteger(p.revision) && typeof p.paused === 'boolean' && Array.isArray(p.tasks)
                    && p.tasks.every(o => validTask(o) && Array.isArray(o.pause_reasons)))) {
                throw new Error(t('invalidResponse'))
            }
            Object.assign(s, { snapshot: body.snapshot, groups: body.data, available: body.available, zone: body.server_offset || '' })
            if (!groupById(s.expanded)) s.expanded = s.groups[0]?.plan_id || ''
        } catch {
            if (current()) s.error = 'planUnavailable'
        } finally {
            if (seq === generation) s.pending = false
        }
    }
    const sync = async enabled => {
        if (!enabled) return reset()
        state.value.enabled = true
        if (state.value.active) await load()
    }
    const switchTab = async active => {
        const s = state.value
        if (!s.enabled || actionsDisabled.value || s.active === active) return
        generation++
        Object.assign(s, { active, pending: false, draft: null })
        if (active) await load()
    }
    const begin = (action, id = '') => {
        const s = state.value
        if (!ready()) return
        const group = groupById(id)
        if (action !== 'create' && !group) return
        s.notice = ''
        s.draft = { action, id, title: group?.title || '', keys: group?.tasks.map(o => o.job_id) || [] }
        if (id) s.expanded = id
        Vue.nextTick(() => document.getElementById('plan-form')?.querySelector('input,button')?.focus())
    }
    const choices = Vue.computed(() => {
        const s = state.value
        const group = groupById(s.draft?.id)
        if (!group) return s.available
        return [...group.tasks, ...s.available.filter(item => sameOwner(item, group))]
    })
    const locked = item => {
        const s = state.value
        const first = s.available.find(row => row.job_id === s.draft?.keys[0])
        return s.draft?.action === 'create' && !!first && !sameOwner(first, item)
    }
    const membersChanged = (draft, group) => draft.keys.length !== group.tasks.length
        || group.tasks.some(row => !draft.keys.includes(row.job_id))
    const canSave = Vue.computed(() => {
        const draft = state.value.draft
        if (!ready() || !draft) return false
        if (draft.action === 'create') return !!draft.title.trim() && draft.keys.length > 0
        const group = groupById(draft.id)
        if (!group || draft.action !== 'change') return !!group
        const title = draft.title.trim()
        return !!title && (title !== group.title || membersChanged(draft, group))
    })
    const submit = async () => {
        if (!canSave.value) return
        const s = state.value
        const { action, id, title, keys } = s.draft
        const sid = loadedSessionId.value
        const seq = generation
        const payload = { session_id: sid, snapshot: s.snapshot }
        if (action === 'create') {
            Object.assign(payload, { title: title.trim(), job_ids: [...keys] })
        } else {
            const group = groupById(id)
            Object.assign(payload, { plan_id: id, revision: group.revision })
            if (action === 'change') {
                if (title.trim() !== group.title) payload.title = title.trim()
                if (membersChanged(s.draft, group)) payload.job_ids = [...keys]
            }
        }
        mutationBusy.value = true
        try {
            const result = await writeApi('plans/' + action, payload)
            if (seq !== generation || sid !== loadedSessionId.value) return
            if (result?.status !== 'ok') {
                s.error = ({ conflict: 'planConflict', forbidden: 'planForbidden', validation: 'planInvalid' })[result?.code] || 'planUnknown'
                return
            }
            s.draft = null
            s.expanded = result.plan_id || ''
            await Promise.all([fetchSessions(), fetchReminders(true)])
            if (sid === loadedSessionId.value && s.snapshot && !s.error) s.notice = title.trim()
        } catch {
            if (seq === generation) s.error = 'planUnknown'
        } finally {
            mutationBusy.value = false
        }
    }
    const status = item => {
        if (item.status === 'scheduled') return item.next_run_time
        if (item.status === 'paused') return item.pause_reasons.map(reason => t('planReason_' + reason)).join(' · ') || t('schedulePaused')
        return t('planStatus_' + item.status)
    }
    return { state, choices, canSave, reset, sync, switchTab, begin, submit, locked, status, ownerName, groupById }
}
