import React, { useEffect, useState } from 'react';
import { LockKeyhole, UserPlus, ShieldCheck, Save, LogOut } from 'lucide-react';

type User = { username: string; role: string; active: number; created_at: string };
type Event = { timestamp: string; username?: string; role?: string; event: string; source: string };

async function api(path: string, options?: RequestInit) {
  const response = await fetch(path, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `Request failed (${response.status})`);
  return data;
}

export function SecurityCenter() {
  const [role, setRole] = useState('user');
  const [username, setUsername] = useState('');
  const [users, setUsers] = useState<User[]>([]);
  const [events, setEvents] = useState<Event[]>([]);
  const [configText, setConfigText] = useState('');
  const [envText, setEnvText] = useState('');
  const [newUsername, setNewUsername] = useState('');
  const [newPassword, setNewPassword] = useState('');
  const [newRole, setNewRole] = useState('user');
  const [message, setMessage] = useState('');

  const refresh = async () => {
    const summary = await api('/api/security/summary');
    setRole(summary.user?.role || 'user');
    setUsername(summary.user?.username || '');
    if (['ceo', 'supervisor'].includes(summary.user?.role)) {
      const settings = await api('/api/admin/settings');
      setConfigText(settings.config_text || '');
      setEnvText(settings.env_text || '');
    }
    if (summary.user?.role === 'ceo') {
      const [accountData, auditData] = await Promise.all([api('/api/security/users'), api('/api/security/audit?limit=100')]);
      setUsers(accountData.users || []);
      setEvents(auditData.events || []);
    }
  };

  useEffect(() => { refresh().catch(error => setMessage(error.message)); }, []);

  const logout = async () => {
    try { await api('/auth/logout', { method: 'POST' }); }
    finally { sessionStorage.removeItem('f35_csrf'); location.href = '/login'; }
  };

  const createUser = async (event: React.FormEvent) => {
    event.preventDefault(); setMessage('');
    try {
      await api('/api/security/users', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ username: newUsername, password: newPassword, role: newRole }) });
      setNewUsername(''); setNewPassword(''); await refresh(); setMessage('Account created. Share its credentials through a private channel.');
    } catch (error) { setMessage((error as Error).message); }
  };

  const saveSettings = async () => {
    setMessage('');
    try {
      await api('/api/admin/settings', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ config_text: configText, env_text: envText }) });
      setMessage('Settings saved. Restart the Cockpit services for environment changes to take effect.');
    } catch (error) { setMessage((error as Error).message); }
  };

  const disableUser = async (name: string) => {
    if (!confirm(`Disable account ${name}?`)) return;
    try { await api(`/api/security/users/${encodeURIComponent(name)}/disable`, { method: 'POST' }); await refresh(); }
    catch (error) { setMessage((error as Error).message); }
  };

  return <section className="max-w-6xl mx-auto space-y-5 text-slate-100">
    <header className="rounded-xl border border-cyan-900 bg-slate-900/90 p-5 flex items-center justify-between gap-4">
      <div className="flex items-center gap-3"><LockKeyhole className="text-cyan-300"/><div><h2 className="text-xl font-bold">Access & Security</h2><p className="text-sm text-slate-400">Signed in as {username} · {role.toUpperCase()}</p></div></div>
      <button onClick={logout} className="rounded-lg border border-slate-700 px-3 py-2 flex items-center gap-2"><LogOut size={16}/> Sign out</button>
    </header>
    <div className="rounded-xl border border-slate-800 bg-slate-900/80 p-5">
      <h3 className="font-bold flex gap-2 items-center"><ShieldCheck className="text-emerald-400"/> Role boundaries</h3>
      <p className="text-sm text-slate-300 mt-2">Telemetry users see operational dashboards and can launch or stop services from this PC. Supervisors can also view and update system configuration and the local environment file. CEOs can manage accounts and review the access audit log.</p>
      <p className="text-xs text-amber-300 mt-2">Use the authenticated local launcher commands in PowerShell: <code>python cockpit_launcher.py --open</code> to start, or <code>python cockpit_launcher.py --stop</code> to stop. Both ask for your Cockpit username and password. Keep Windows sign-in restricted to trusted operators.</p>
    </div>
    {['ceo', 'supervisor'].includes(role) && <div className="grid lg:grid-cols-2 gap-4">
      <label className="rounded-xl border border-slate-800 bg-slate-900/80 p-4 text-sm">config_enhanced.yaml<textarea value={configText} onChange={e => setConfigText(e.target.value)} spellCheck={false} className="mt-2 w-full h-96 rounded bg-slate-950 border border-slate-700 p-3 font-mono text-xs"/></label>
      <label className="rounded-xl border border-slate-800 bg-slate-900/80 p-4 text-sm">.env · credentials and local settings<textarea value={envText} onChange={e => setEnvText(e.target.value)} spellCheck={false} className="mt-2 w-full h-96 rounded bg-slate-950 border border-slate-700 p-3 font-mono text-xs"/></label>
      <button onClick={saveSettings} className="rounded-lg bg-cyan-700 hover:bg-cyan-600 px-4 py-3 flex gap-2 items-center justify-center"><Save size={16}/> Save settings</button>
    </div>}
    {role === 'ceo' && <>
      <div className="rounded-xl border border-slate-800 bg-slate-900/80 p-5">
        <h3 className="font-bold mb-4 flex gap-2 items-center"><UserPlus className="text-cyan-300"/> Manage local accounts</h3>
        <form onSubmit={createUser} className="grid md:grid-cols-4 gap-3">
          <input value={newUsername} onChange={e => setNewUsername(e.target.value)} placeholder="Username" required className="rounded bg-slate-950 border border-slate-700 p-2"/>
          <input value={newPassword} onChange={e => setNewPassword(e.target.value)} placeholder="Temporary password · 14+ chars" type="password" minLength={14} required className="rounded bg-slate-950 border border-slate-700 p-2"/>
          <select value={newRole} onChange={e => setNewRole(e.target.value)} className="rounded bg-slate-950 border border-slate-700 p-2"><option value="user">Telemetry user</option><option value="supervisor">Supervisor / installer</option><option value="ceo">CEO</option></select>
          <button className="rounded bg-cyan-700 p-2 font-bold">Create account</button>
        </form>
        <div className="mt-4 space-y-2">{users.map(user => <div key={user.username} className="flex justify-between rounded bg-slate-950 p-3 text-sm"><span>{user.username} · {user.role} · {user.active ? 'active' : 'disabled'}</span>{user.active && user.username.toLowerCase() !== username.toLowerCase() && <button onClick={() => disableUser(user.username)} className="text-rose-300">Disable</button>}</div>)}</div>
      </div>
      <div className="rounded-xl border border-slate-800 bg-slate-900/80 p-5"><h3 className="font-bold mb-3">Recent security events</h3><div className="max-h-72 overflow-auto space-y-1">{events.map((event, index) => <div key={`${event.timestamp}-${index}`} className="text-xs text-slate-300 border-b border-slate-800 py-2">{event.timestamp} · {event.username || 'unknown'} · {event.event} · {event.source}</div>)}</div></div>
    </>}
    {message && <p role="status" className="rounded bg-slate-900 p-3 text-sm text-amber-300">{message}</p>}
  </section>;
}
