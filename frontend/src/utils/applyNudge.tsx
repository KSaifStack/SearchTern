import { Button } from '@mantine/core'
import { notifications } from '@mantine/notifications'
import { BookmarkSimpleIcon } from '@phosphor-icons/react'
import type { JobStatus, TrackedJob } from '../components/TrackerContext'
import { makeJobFingerprint } from './jobFingerprint'
import { captureEvent } from '../lib/posthog'

type ApplyJob = { company: string; role: string; location?: string; link?: string }
type AddJob = (job: Omit<TrackedJob, 'id' | 'status' | 'dateAdded'>, status?: JobStatus) => void

/**
 * After an Apply click on an untracked role, offer a one-click "Save as
 * Applied". Most users who click Apply never come back to mark it themselves.
 */
export function nudgeApplied(job: ApplyJob, tracked: boolean, addJob: AddJob, surface: string) {
  if (tracked) return
  const id = `apply-nudge-${makeJobFingerprint(job.company, job.role, job.location ?? '')}`
  notifications.show({
    id,
    title: 'Applied? Save it to your tracker',
    message: (
      <Button
        size="compact-xs"
        variant="light"
        leftSection={<BookmarkSimpleIcon size={12} />}
        onClick={() => {
          addJob(
            {
              company: job.company,
              role: job.role,
              location: job.location ?? '',
              link: job.link ?? '',
              dateApplied: new Date().toISOString(),
            },
            'Applied',
          )
          captureEvent('apply_nudge_clicked', { surface })
          notifications.hide(id)
        }}
      >
        Save as Applied
      </Button>
    ),
    color: 'teal',
    autoClose: 8000,
  })
}
