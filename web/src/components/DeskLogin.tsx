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

function toSignedOutVisitorSession(prev: DeskSession | null): DeskSession | null {
  if (!prev) return null;
  return {
    accessToken: null,
    refreshToken: null,
    expiresAt: null,
    actor: {
      user_id: null,
      email: null,
      authenticated: false,
    },
    role: 'visitor',
    workspaceId: prev.workspaceId,
    generation: prev.generation,
    currentPolicyId: prev.currentPolicyId,
    demoLogin: prev.demoLogin,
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
  const authGenRef = useRef<number>(0);
  const onSessionRef = useRef(onSession);
  onSessionRef.current = onSession;

  const session = externalSession ?? internalSession;
  const sessionRef = useRef<DeskSession | null>(session);
  sessionRef.current = session;

  const publishSession = useCallback((next: DeskSession | null) => {
    sessionRef.current = next;
    setInternalSession(next);
    onSessionRef.current(next);
  }, []);

  const clearAuthenticationImmediately = useCallback((): number => {
    const gen = ++authGenRef.current;
    publishSession(toSignedOutVisitorSession(sessionRef.current));
    return gen;
  }, [publishSession]);

  const refreshVisitorMetadata = useCallback(
    async (expectedGen: number) => {
      try {
        const visitorResp = await fetchDeskSession(null);
        if (authGenRef.current !== expectedGen) return;
        publishSession(toDeskSession(visitorResp));
      } catch (err) {
        if (authGenRef.current !== expectedGen) return;
        setError(err instanceof DeskApiError ? err.message : 'Unable to refresh visitor metadata.');
      }
    },
    [publishSession]
  );

  const getAuthClient = useCallback(
    (demoLogin?: DemoLoginInfo | null): SupabaseClient | null => {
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
        if (event === 'SIGNED_OUT') {
          const cur = sessionRef.current;
          const hadAuth = Boolean(
            cur && (cur.accessToken || cur.actor.authenticated || cur.role !== 'visitor')
          );
          if (hadAuth) {
            const gen = clearAuthenticationImmediately();
            void refreshVisitorMetadata(gen);
          }
          return;
        }
        if (event === 'TOKEN_REFRESHED' && authSession?.access_token) {
          const gen = authGenRef.current;
          void fetchDeskSession(authSession.access_token)
            .then((verified) => {
              if (authGenRef.current !== gen) return;
              publishSession(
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
    },
    [clearAuthenticationImmediately, publishSession, refreshVisitorMetadata]
  );

  useEffect(() => {
    return () => {
      authSubRef.current?.unsubscribe();
      authSubRef.current = null;
    };
  }, []);

  const bootstrapSession = useCallback(async () => {
    const gen = ++authGenRef.current;
    setInitializing(true);
    setError(null);
    try {
      const anonResp = await fetchDeskSession(null);
      if (authGenRef.current !== gen) return;
      const client = getAuthClient(anonResp.demo_login);
      if (client) {
        const { data } = await client.auth.getSession();
        if (authGenRef.current !== gen) return;
        const existing = data.session;
        if (existing?.access_token) {
          try {
            const authedResp = await fetchDeskSession(existing.access_token);
            if (authGenRef.current !== gen) return;
            publishSession(
              toDeskSession(authedResp, {
                accessToken: existing.access_token,
                refreshToken: existing.refresh_token ?? null,
                expiresAt: existing.expires_at ?? null,
              })
            );
            return;
          } catch (authErr) {
            if (authGenRef.current !== gen) return;
            if (authErr instanceof DeskApiError && authErr.status === 401) {
              await client.auth.signOut().catch(() => {});
            }
          }
        }
      }
      if (authGenRef.current !== gen) return;
      publishSession(toDeskSession(anonResp));
    } catch (err) {
      if (authGenRef.current !== gen) return;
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
      if (authGenRef.current === gen) {
        setInitializing(false);
      }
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
    const gen = ++authGenRef.current;
    try {
      const { data, error: signInError } = await client.auth.signInWithPassword({
        email: trimmedEmail,
        password: loginPassword,
      });
      if (authGenRef.current !== gen) return;
      if (signInError || !data.session?.access_token) {
        setError(signInError?.message || 'Sign-in rejected by Supabase Auth.');
        return;
      }

      const verified = await fetchDeskSession(data.session.access_token);
      if (authGenRef.current !== gen) return;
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
      if (authGenRef.current !== gen) return;
      if (err instanceof DeskApiError) {
        setError(`Authentication failed (${err.status}): ${err.message}`);
      } else {
        setError(err instanceof Error ? err.message : 'Unable to complete sign-in.');
      }
    } finally {
      if (authGenRef.current === gen) {
        setBusy(false);
      }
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
    const gen = ++authGenRef.current;
    try {
      const { data, error: refreshErr } = await client.auth.refreshSession();
      if (authGenRef.current !== gen) return;
      if (refreshErr || !data.session?.access_token) {
        const status = (refreshErr as { status?: number } | null)?.status;
        const { data: current } = await client.auth
          .getSession()
          .catch(() => ({ data: { session: null } }));
        if (!current.session?.access_token || status === 400 || status === 401) {
          const clearedGen = clearAuthenticationImmediately();
          await client.auth.signOut().catch(() => {});
          void refreshVisitorMetadata(clearedGen);
        }
        setError(refreshErr?.message || 'Session refresh failed; please sign in again.');
        return;
      }
      const verified = await fetchDeskSession(data.session.access_token);
      if (authGenRef.current !== gen) return;
      publishSession(
        toDeskSession(verified, {
          accessToken: data.session.access_token,
          refreshToken: data.session.refresh_token ?? null,
          expiresAt: data.session.expires_at ?? null,
        })
      );
    } catch (err) {
      if (authGenRef.current !== gen) return;
      setError(err instanceof DeskApiError ? err.message : 'Failed to refresh desk session.');
    } finally {
      setBusy(false);
    }
  };

  const handleSignOut = async () => {
    setError(null);
    setBusy(true);
    const demoLogin = sessionRef.current?.demoLogin;
    // Clear local and parent auth immediately before Supabase sign-out or visitor metadata fetch.
    const gen = clearAuthenticationImmediately();
    try {
      const client = getAuthClient(demoLogin);
      if (client) {
        await client.auth.signOut().catch(() => {});
      }
      await refreshVisitorMetadata(gen);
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
