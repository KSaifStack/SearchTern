export {
    ACTIVE_STATUSES,
    CLOSED_STATUSES,
    STATUSES,
    STATUS_LABELS,
} from './jobStatus';

import { statusColor } from './jobStatus';
import type { JobStatus } from '../components/TrackerContext';

export function statusColorText(status: JobStatus): string {
    return statusColor(status);
}
