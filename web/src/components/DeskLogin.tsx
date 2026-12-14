import React, { useCallback, useEffect, useRef, useState } from 'react';
import { createClient, type SupabaseClient } from '@supabase/supabase-js';
import {
  Clock,
  Eye,
  KeyRound,
  LogIn,
  LogOut,
  RefreshCw,
  ShieldCheck,
  UserCheck,
} from 'lucide-react';
import type { DemoLoginInfo, DeskSession, DeskSessionResponse } from '../types/desk';
import { DeskApiError, fetchDeskSession } from '../utils/deskApi';

export interface DeskLoginProps {
  onSession: (session: DeskSession | null) => void;
  session?: DeskSession | null;
  retrySignal?: number;
}

const DEFAULT_RESET_NOTICE =
  'Nightly at 00:17 ICT (17:17 UTC); retired demo workspaces retained 7 days';

function toDeskSession(
  resp: DeskSessionResponse,
  tokens?: { accessToken: string | null; refreshToken: string | null; expiresAt: number | null }
): DeskSession {
  return {
    accessToken: tokens?.accessToken ?? null,
    refreshToken: tokens?.refreshToken ?? null,
    expiresAt: tokens?.expiresAt ?? null,
    actor: resp.actor,
    role: resp.role,
    workspaceId: resp.workspace_id,
    generation: resp.generation,
    currentPolicyId: resp.current_policy_id,
    demoLogin: resp.demo_login,
  };
}

export const DeskLogin: React.FC<DeskLoginProps> = ({
  onSession,
  session: externalSession,
  retrySignal = 0,
}) => {
  const [internalSession, setInternalSession] = useState<DeskSession | null>(
    externalSession ?? null
  );
  const [busy, setBusy] = useState<boolean>(false);
  const [initializing, setInitializing] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);
  const [showCustomForm, setShowCustomForm] = useState<boolean>(false);
  const [email, setEmail] = useState<string>('');
  const [password, setPassword] = useState<string>('');

  const supabaseRef = useRef<SupabaseClient | null>(null);
  const supabaseKeyRef = useRef<string>('');
  const authSubRef = useRef<{ unsubscribe: () => void } | null>(null);
  const onSessionRef = useRef(onSession);
  onSessionRef.current = onSession;

  const session = externalSession ?? internalSession;
  const sessionRef = useRef<DeskSession | null>(session);
  sessionRef.current = session;

  const getAuthClient = useCallback((demoLogin?: DemoLoginInfo | null): SupabaseClient | null => {
    const url = (demoLogin?.supabase_url ?? '').trim();
    const anonKey = (demoLogin?.supabase_anon_key ?? '').trim();
    if (!url || !anonKey) return null;
    const cacheKey = `${url}::${anonKey}`;
    if (supabaseRef.current && supabaseKeyRef.current === cacheKey) {
      return supabaseRef.current;
    }
    // Auth-only Supabase client using public anon/publishable key.
    // Never calls .from(...) — all workflow reads/writes go through FastAPI /api/desk/*.
    const client = createClient(url, anonKey, {
      auth: {
        persistSession: true,
        autoRefreshToken: true,
        detectSessionInUrl: false,
      },
    });
    authSubRef.current?.unsubscribe();
    const { data: listener } = client.auth.onAuthStateChange((event, authSession) => {
      if (event === 'TOKEN_REFRESHED' && authSession?.access_token) {
        void fetchDeskSession(authSession.access_token)
          .then((verified) => {
            setInternalSession(
              toDeskSession(verified, {
                accessToken: authSession.access_token,
                refreshToken: authSession.refresh_token ?? null,
                expiresAt: authSession.expires_at ?? null,
              })
            );
            onSessionRef.current(
              toDeskSession(verified, {
                accessToken: authSession.access_token,
                refreshToken: authSession.refresh_token ?? null,
                expiresAt: authSession.expires_at ?? null,
              })
            );
          })
          .catch(() => {
            // Keep existing UI state; next panel request surfaces auth/network error visibly.
          });
      }
    });
    authSubRef.current = listener?.subscription ?? null;
    supabaseRef.current = client;
    supabaseKeyRef.current = cacheKey;
    return client;
  }, []);

  useEffect(() => {
    return () => {
      authSubRef.current?.unsubscribe();
      authSubRef.current = null;
    };
  }, []);

  const publishSession = useCallback((next: DeskSession | null) => {
    setInternalSession(next);
    onSessionRef.current(next);
  }, []);

  const bootstrapSession = useCallback(async () => {
    setInitializing(true);
    setError(null);
    try {
      const anonResp = await fetchDeskSession(null);
      const client = getAuthClient(anonResp.demo_login);
      if (client) {
        const { data } = await client.auth.getSession();
        const existing = data.session;
        if (existing?.access_token) {
          try {
            const authedResp = await fetchDeskSession(existing.access_token);
            publishSession(
              toDeskSession(authedResp, {
                accessToken: existing.access_token,
                refreshToken: existing.refresh_token ?? null,
                expiresAt: existing.expires_at ?? null,
              })
            );
            return;
          } catch (authErr) {
            if (authErr instanceof DeskApiError && authErr.status === 401) {
              await client.auth.signOut().catch(() => {});
            }
          }
        }
      }
      publishSession(toDeskSession(anonResp));
    } catch (err) {
      const msg =
        err instanceof DeskApiError
          ? err.message
          : 'Unable to reach /api/desk/session. Offline mode active.';
      setError(msg);
      // Preserve last known read session when already loaded so panels can retain their stale snapshots.
      if (!sessionRef.current) {
        publishSession(null);
      }
    } finally {
      setInitializing(false);
    }
  }, [getAuthClient, publishSession]);

  useEffect(() => {
    void bootstrapSession();
  }, [bootstrapSession, retrySignal]);

  const signInWithCredentials = async (loginEmail: string, loginPassword: string) => {
    setError(null);
    const trimmedEmail = loginEmail.trim();
    if (!trimmedEmail || !loginPassword) {
      setError('Email and password are required to sign in.');
      return;
    }

    const demoLogin = session?.demoLogin;
    const client = getAuthClient(demoLogin);
    if (!client) {
      setError('Supabase Auth configuration is unavailable from /api/desk/session.');
      return;
    }

    setBusy(true);
    try {
      const { data, error: signInError } = await client.auth.signInWithPassword({
        email: trimmedEmail,
        password: loginPassword,
      });
      if (signInError || !data.session?.access_token) {
        setError(signInError?.message || 'Sign-in rejected by Supabase Auth.');
        return;
      }

      const verified = await fetchDeskSession(data.session.access_token);
      publishSession(
        toDeskSession(verified, {
          accessToken: data.session.access_token,
          refreshToken: data.session.refresh_token ?? null,
          expiresAt: data.session.expires_at ?? null,
        })
      );
      setShowCustomForm(false);
      setPassword('');
    } catch (err) {
      if (err instanceof DeskApiError) {
        setError(`Authentication failed (${err.status}): ${err.message}`);
      } else {
        setError(err instanceof Error ? err.message : 'Unable to complete sign-in.');
      }
    } finally {
      setBusy(false);
    }
  };

  const handleRefreshSession = async () => {
    setError(null);
    const client = getAuthClient(session?.demoLogin);
    if (!client) {
      await bootstrapSession();
      return;
    }
    setBusy(true);
    try {
      const { data, error: refreshErr } = await client.auth.refreshSession();
      if (refreshErr || !data.session?.access_token) {
        setError(refreshErr?.message || 'Session refresh failed; please sign in again.');
        return;
      }
      const verified = await fetchDeskSession(data.session.access_token);
      publishSession(
        toDeskSession(verified, {
          accessToken: data.session.access_token,
          refreshToken: data.session.refresh_token ?? null,
          expiresAt: data.session.expires_at ?? null,
        })
      );
    } catch (err) {
      setError(err instanceof DeskApiError ? err.message : 'Failed to refresh desk session.');
    } finally {
      setBusy(false);
    }
  };

  const handleSignOut = async () => {
    setError(null);
    setBusy(true);
    try {
      const client = getAuthClient(session?.demoLogin);
      if (client) {
        await client.auth.signOut().catch(() => {});
      }
      const visitorResp = await fetchDeskSession(null);
      publishSession(toDeskSession(visitorResp));
    } catch (err) {
      setError(err instanceof DeskApiError ? err.message : 'Unable to reset to visitor session.');
    } finally {
      setBusy(false);
    }
  };

  const demoLogin = session?.demoLogin;
  const resetNotice = demoLogin?.reset_schedule || DEFAULT_RESET_NOTICE;
  const isAuthed = Boolean(session?.actor.authenticated && session.accessToken);

  return (
    <div className="desk-auth-bar" data-testid="desk-login-bar">
      <div className="desk-auth-row">
        <div className="desk-auth-identity">
          <span
            className={`desk-role-pill role-${session?.role ?? 'visitor'}`}
            data-testid="desk-role-badge"
          >
            {session?.role === 'maker' && <UserCheck size={11} />}
            {session?.role === 'checker' && <ShieldCheck size={11} />}
            {(!session || session.role === 'visitor') && <Eye size={11} />}
            <span>
              {session?.role === 'maker'
                ? 'MAKER · ANALYST'
                : session?.role === 'checker'
                  ? 'CHECKER · HEAD OF RISK'
                  : 'VISITOR · READ-ONLY'}
            </span>
          </span>

          {session?.actor.email && (
            <span className="mono desk-auth-email">{session.actor.email}</span>
          )}

          {session?.generation !== null && session?.generation !== undefined && (
            <span className="tag-pill mono" data-testid="desk-generation-badge">
              Demo Gen {session.generation}
            </span>
          )}

          <span className="desk-reset-notice" title={resetNotice}>
            <Clock size={11} />
            <span>{resetNotice}</span>
          </span>
        </div>

        <div className="desk-auth-actions">
          {!isAuthed ? (
            <>
              {demoLogin?.enabled && demoLogin.maker_email && demoLogin.maker_password && (
                <button
                  type="button"
                  className="btn btn-xs"
                  disabled={busy || initializing}
                  onClick={() =>
                    void signInWithCredentials(
                      demoLogin.maker_email!,
                      demoLogin.maker_password!
                    )
                  }
                >
                  <LogIn size={11} /> Sign In as Maker
                </button>
              )}

              {demoLogin?.enabled && demoLogin.checker_email && demoLogin.checker_password && (
                <button
                  type="button"
                  className="btn btn-xs"
                  disabled={busy || initializing}
                  onClick={() =>
                    void signInWithCredentials(
                      demoLogin.checker_email!,
                      demoLogin.checker_password!
                    )
                  }
                >
                  <ShieldCheck size={11} /> Sign In as Checker
                </button>
              )}

              <button
                type="button"
                className={`btn btn-xs ${showCustomForm ? 'active' : ''}`}
                disabled={busy || initializing}
                onClick={() => setShowCustomForm((v) => !v)}
              >
                <KeyRound size={11} /> {showCustomForm ? 'Hide Login' : 'Email Login'}
              </button>

              <button
                type="button"
                className="btn btn-xs"
                disabled={busy || initializing}
                onClick={() => void bootstrapSession()}
                title="Browse as read-only visitor"
              >
                <Eye size={11} /> Visitor
              </button>
            </>
          ) : (
            <>
              <button
                type="button"
                className="btn btn-xs"
                disabled={busy}
                onClick={() => void handleRefreshSession()}
                title="Refresh authentication token"
              >
                <RefreshCw size={11} /> Refresh Session
              </button>
              <button
                type="button"
                className="btn btn-xs"
                disabled={busy}
                onClick={() => void handleSignOut()}
              >
                <LogOut size={11} /> Sign Out
              </button>
            </>
          )}
        </div>
      </div>

      {!isAuthed && demoLogin?.enabled && (
        <div className="desk-demo-creds" data-testid="desk-demo-credentials">
          <span className="desk-demo-creds-label">Demo Accounts:</span>
          {demoLogin.maker_email && (
            <span className="mono">
              Maker: <strong>{demoLogin.maker_email}</strong>
              {demoLogin.maker_password ? ` / ${demoLogin.maker_password}` : ''}
            </span>
          )}
          {demoLogin.checker_email && (
            <span className="mono">
              Checker: <strong>{demoLogin.checker_email}</strong>
              {demoLogin.checker_password ? ` / ${demoLogin.checker_password}` : ''}
            </span>
          )}
          <span className="desk-demo-creds-note">
            Public demo sandbox writes only · System workspace is never browser-writable.
          </span>
        </div>
      )}

      {showCustomForm && !isAuthed && (
        <form
          className="desk-login-form"
          onSubmit={(e) => {
            e.preventDefault();
            void signInWithCredentials(email, password);
          }}
        >
          <input
            type="email"
            className="k-input"
            aria-label="Demo email"
            placeholder="Email address"
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            disabled={busy}
            required
          />
          <input
            type="password"
            className="k-input"
            aria-label="Demo password"
            placeholder="Password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            disabled={busy}
            required
          />
          <button type="submit" className="btn btn-xs active" disabled={busy}>
            <LogIn size={11} /> {busy ? 'Signing In…' : 'Sign In'}
          </button>
        </form>
      )}

      {error && (
        <div className="desk-alert-banner desk-alert-error" role="alert">
          <span>{error}</span>
          <button
            type="button"
            className="btn-link"
            onClick={() => void bootstrapSession()}
            disabled={busy}
          >
            Retry
          </button>
        </div>
      )}
    </div>
  );
};
