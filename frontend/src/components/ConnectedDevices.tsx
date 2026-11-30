import type { TFunction } from 'i18next'
import { useTranslation } from 'react-i18next'
import { useEndSession, useSessions, useSignOutOthers, type DeviceSession } from '../api/sessions'
import { errorMessage } from '../lib/errors'
import { formatDateTime } from '../lib/format'

function deviceName(session: DeviceSession, t: TFunction): string {
  const { browser, os } = session
  if (browser && os) return t('devices.browserOn', { browser, os })
  if (browser) return browser
  if (os) return t('devices.unknownBrowserOn', { os })
  return t('devices.unknown')
}

/** The devices signed in to the account, with a way to end any of the others. */
export function ConnectedDevices() {
  const { t } = useTranslation()
  const sessions = useSessions()
  const end = useEndSession()
  const signOutOthers = useSignOutOthers()

  if (!sessions.data) return null
  const others = sessions.data.filter((s) => !s.current)
  const error = end.error ?? signOutOthers.error

  return (
    <section className="card space-y-4 p-5" aria-labelledby="devices-title">
      <div className="space-y-1">
        <h2 id="devices-title" className="font-semibold">{t('devices.title')}</h2>
        <p className="text-sm text-muted">{t('devices.help')}</p>
      </div>

      <ul className="divide-y divide-line">
        {sessions.data.map((session) => {
          const name = deviceName(session, t)
          return (
            <li key={session.id} className="flex items-center gap-3 py-3 first:pt-0 last:pb-0">
              <div className="min-w-0 flex-1 space-y-0.5">
                <p className="flex flex-wrap items-center gap-2 font-semibold">
                  <span className="break-words">{name}</span>
                  {session.current && (
                    <span className="rounded-full bg-primary-soft px-2 py-0.5 text-xs font-semibold text-primary">
                      {t('devices.thisDevice')}
                    </span>
                  )}
                </p>
                <p className="text-sm text-muted">
                  {session.current
                    ? t('devices.activeNow')
                    : t('devices.lastSeen', { date: formatDateTime(session.last_seen_at) })}
                </p>
                <p className="text-sm text-muted">
                  {t('devices.signedIn', { date: formatDateTime(session.created_at) })}
                  {session.second_factor && ' · ' + t('devices.withMfa')}
                </p>
              </div>
              {!session.current && (
                <button type="button" className="btn-secondary min-h-9 shrink-0 px-3 text-sm"
                  disabled={end.isPending && end.variables === session.id}
                  aria-label={t('devices.endLabel', { device: name })}
                  onClick={() => end.mutate(session.id)}>
                  {t('devices.end')}
                </button>
              )}
            </li>
          )
        })}
      </ul>

      {error && <p role="alert" className="text-sm text-danger">{errorMessage(error, t)}</p>}

      {others.length > 0 ? (
        <button type="button" className="btn-secondary w-full" disabled={signOutOthers.isPending}
          onClick={() => { if (window.confirm(t('devices.signOutOthersConfirm'))) signOutOthers.mutate() }}>
          {t('devices.signOutOthers')}
        </button>
      ) : (
        <p className="text-sm text-muted">{t('devices.onlyThis')}</p>
      )}
    </section>
  )
}
