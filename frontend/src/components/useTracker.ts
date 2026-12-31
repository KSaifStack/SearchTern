import { createContext, useContext } from 'react';
import type { ActivityEvent, JobStatus, TrackedJob } from './TrackerContext';

export type AddJobInput = Omit<TrackedJob, 'id' | 'status' | 'dateAdded'> & { dateAdded?: string };

export interface TrackerContextType {
    trackedJobs: TrackedJob[];
    activityLog: ActivityEvent[];
    syncing: boolean;
    /**
     * Add a job to the tracker. The stable fingerprint id is computed
     * internally from company + role + location — do NOT pass a DB id.
     */
    addJob: (job: AddJobInput, status?: JobStatus) => void;
    updateJobStatus: (id: string, newStatus: JobStatus) => void;
    editJob: (id: string, updatedFields: Partial<TrackedJob>) => void;
    removeJob: (id: string) => void;
    /** Returns true if a job with the same company+role+location fingerprint is tracked. */
    isJobTracked: (company: string, role: string, location: string) => boolean;
}

/**
 * Context + hook live here, not in TrackerContext.tsx: that file exports the
 * provider component, and a module that exports both a component and a hook
 * opts out of Fast Refresh (react-refresh/only-export-components).
 */
export const TrackerContext = createContext<TrackerContextType | undefined>(undefined);

export const useTracker = () => {
    const context = useContext(TrackerContext);
    if (!context) throw new Error("useTracker must be used within a TrackerProvider");
    return context;
};
