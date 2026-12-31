import React, { useEffect, useState } from 'react';
import { Modal, TextInput, Select, Textarea } from '@mantine/core';
import { DateInput } from '@mantine/dates';
import '@mantine/dates/styles.css';
import { CaretDown } from '@phosphor-icons/react';
import type { JobStatus, TrackedJob } from './TrackerContext';
import { JobCard } from './JobCard';
import { STATUSES, STATUS_LABELS, normalizeStatus, statusLabel } from '../utils/jobStatus';
import { formatShortDate, getStageHistory, isoDate, parseDateOnly } from '../utils/tracker';
import { getLocalResumes } from '../services/resumeStorage';

import '../styles/JobModal.css';

interface JobModalProps {
    opened: boolean;
    onClose: () => void;
    editingJob: TrackedJob | null;
    initialStatus: JobStatus;
    onSave: (job: Partial<TrackedJob>, isNew: boolean) => void;
    onDelete: (id: string) => void;
}

const PRIORITY_OPTIONS = [
    { value: '1', label: 'High' },
    { value: '2', label: 'Medium' },
    { value: '3', label: 'Low' },
];

const STATUS_OPTIONS = STATUSES.map(status => ({ value: status, label: STATUS_LABELS[status] }));

export const JobModal: React.FC<JobModalProps> = ({ opened, onClose, editingJob, initialStatus, onSave, onDelete }) => {
    const [formData, setFormData] = useState({
        company: '',
        role: '',
        location: '',
        status: 'Saved' as JobStatus,
        dateApplied: null as Date | null,
        nextStep: '',
        nextStepDate: null as Date | null,
        priority: '',
        resumeVersion: '',
        compensation: '',
        contact: '',
        notes: '',
        link: '',
    });
    const [resumes, setResumes] = useState<string[]>([]);
    const [errors, setErrors] = useState({ company: false, role: false });
    const [showMore, setShowMore] = useState(false);

    useEffect(() => {
        if (!opened) return;
        let mounted = true;
        getLocalResumes()
            .then(list => { if (mounted) setResumes(list.map(r => r.name)); })
            .catch(() => { /* local resume store unavailable */ });
        return () => { mounted = false; };
    }, [opened]);

    // Reseed the form when the modal opens or is pointed at another job. Done
    // during render (not in an effect) so the first committed frame already
    // shows the right job.
    const [seed, setSeed] = useState({ opened: false, editingJob, initialStatus });
    if (seed.opened !== opened || seed.editingJob !== editingJob || seed.initialStatus !== initialStatus) {
        setSeed({ opened, editingJob, initialStatus });
        if (opened) {
            setErrors({ company: false, role: false });
            setShowMore(Boolean(editingJob));
            if (editingJob) {
                setFormData({
                    company: editingJob.company || '',
                    role: editingJob.role || '',
                    location: editingJob.location || '',
                    status: normalizeStatus(editingJob.status),
                    dateApplied: parseDateOnly(editingJob.dateApplied),
                    nextStep: editingJob.nextStep || '',
                    nextStepDate: parseDateOnly(editingJob.nextStepDate),
                    priority: editingJob.priority ? String(editingJob.priority) : '',
                    resumeVersion: editingJob.resumeVersion || '',
                    compensation: editingJob.compensation || '',
                    contact: editingJob.contact || '',
                    notes: editingJob.notes || '',
                    link: editingJob.link || '',
                });
            } else {
                setFormData({
                    company: '',
                    role: '',
                    location: '',
                    status: normalizeStatus(initialStatus) || 'Saved',
                    dateApplied: null,
                    nextStep: '',
                    nextStepDate: null,
                    priority: '',
                    resumeVersion: '',
                    compensation: '',
                    contact: '',
                    notes: '',
                    link: '',
                });
            }
        }
    }

    const handleSave = () => {
        const companyError = !formData.company.trim();
        const roleError = !formData.role.trim();

        if (companyError || roleError) {
            setErrors({ company: companyError, role: roleError });
            return;
        }

        const priorityNum = Number(formData.priority);
        onSave({
            company: formData.company,
            role: formData.role,
            location: formData.location,
            status: formData.status,
            dateApplied: formData.dateApplied ? isoDate(formData.dateApplied) : '',
            nextStep: formData.nextStep.trim(),
            nextStepDate: formData.nextStepDate ? isoDate(formData.nextStepDate) : '',
            priority: formData.priority && priorityNum >= 1 && priorityNum <= 3 ? priorityNum : undefined,
            resumeVersion: formData.resumeVersion.trim(),
            compensation: formData.compensation.trim(),
            contact: formData.contact.trim(),
            notes: formData.notes,
            link: formData.link,
        }, !editingJob);
    };

    const previewJob: TrackedJob = {
        id: 'preview',
        company: formData.company,
        role: formData.role,
        location: formData.location,
        link: formData.link,
        status: formData.status,
        dateAdded: new Date().toISOString(),
        dateApplied: formData.dateApplied ? formData.dateApplied.toISOString() : undefined,
        nextStep: formData.nextStep || undefined,
        nextStepDate: formData.nextStepDate ? isoDate(formData.nextStepDate) : undefined,
        priority: formData.priority ? Number(formData.priority) : undefined,
        notes: formData.notes,
    };

    const resumeOptions = Array.from(new Set([
        ...resumes,
        ...(formData.resumeVersion ? [formData.resumeVersion] : []),
    ])).map(name => ({ value: name, label: name }));

    const history = editingJob ? getStageHistory(editingJob) : [];

    return (
        <Modal
            opened={opened}
            onClose={onClose}
            title={editingJob ? "Edit Application" : "Add Application"}
            size="lg"
        >
            <div className="modal-form-container">
                {(formData.company.trim() || formData.role.trim()) && (
                    <div className="modal-card-preview">
                        <JobCard job={previewJob} />
                    </div>
                )}
                <div className="modal-field-grid">
                    <TextInput
                        label="Company Name"
                        placeholder="e.g. Google"
                        value={formData.company}
                        onChange={e => {
                            setFormData({ ...formData, company: e.target.value });
                            if (e.target.value.trim()) setErrors({ ...errors, company: false });
                        }}
                        error={errors.company ? "Company name is required" : null}
                        required
                    />
                    <TextInput
                        label="Role"
                        placeholder="e.g. Software Engineer Intern"
                        value={formData.role}
                        onChange={e => {
                            setFormData({ ...formData, role: e.target.value });
                            if (e.target.value.trim()) setErrors({ ...errors, role: false });
                        }}
                        error={errors.role ? "Role is required" : null}
                        required
                    />
                </div>

                <Select
                    label="Status"
                    data={STATUS_OPTIONS}
                    value={formData.status}
                    onChange={(val) => setFormData({ ...formData, status: normalizeStatus(val) })}
                />

                <button
                    type="button"
                    className="modal-more-toggle"
                    aria-expanded={showMore}
                    onClick={() => setShowMore(prev => !prev)}
                >
                    <span>{showMore ? 'Hide extra details' : 'Add more details (optional)'}</span>
                    <CaretDown size={16} weight="bold" />
                </button>

                {showMore && (
                    <div className="modal-more-fields">
                        <TextInput label="Location" placeholder="e.g. Remote, or New York, NY" value={formData.location} onChange={e => setFormData({ ...formData, location: e.target.value })} />

                        <div className="group grow">
                            <DateInput
                                label="Date Applied"
                                value={formData.dateApplied}
                                onChange={(val) => setFormData({ ...formData, dateApplied: val ? new Date(val) : null })}
                                clearable
                            />
                            <Select
                                label="Priority"
                                placeholder="Optional"
                                clearable
                                data={PRIORITY_OPTIONS}
                                value={formData.priority || null}
                                onChange={(val) => setFormData({ ...formData, priority: val || '' })}
                            />
                        </div>

                        <div className="group grow">
                            <TextInput
                                label="Next Step"
                                placeholder="Follow up, OA deadline, interview…"
                                value={formData.nextStep}
                                onChange={e => setFormData({ ...formData, nextStep: e.target.value })}
                            />
                            <DateInput
                                label="Next Step Date"
                                value={formData.nextStepDate}
                                onChange={(val) => setFormData({ ...formData, nextStepDate: val ? new Date(val) : null })}
                                clearable
                            />
                        </div>

                        <div className="group grow">
                            <TextInput
                                label="Resume Version"
                                placeholder={resumeOptions.length ? 'Pick synced resume or type label' : 'e.g. SWE v3'}
                                list="resume-version-options"
                                value={formData.resumeVersion}
                                onChange={e => setFormData({ ...formData, resumeVersion: e.target.value })}
                            />
                            <datalist id="resume-version-options">
                                {resumeOptions.map(opt => (
                                    <option key={opt.value} value={opt.value} />
                                ))}
                            </datalist>
                            <TextInput label="Job Link" placeholder="https://..." value={formData.link} onChange={e => setFormData({ ...formData, link: e.target.value })} />
                        </div>

                        <div className="group grow">
                            <TextInput
                                label="Compensation"
                                placeholder="e.g. $45/hr or $120k"
                                value={formData.compensation}
                                onChange={e => setFormData({ ...formData, compensation: e.target.value })}
                            />
                            <TextInput
                                label="Contact"
                                placeholder="Recruiter, email, or referral"
                                value={formData.contact}
                                onChange={e => setFormData({ ...formData, contact: e.target.value })}
                            />
                        </div>

                        <Textarea
                            label="Notes"
                            placeholder="Interview questions, recruiter names, salary, etc."
                            minRows={2}
                            value={formData.notes}
                            onChange={e => setFormData({ ...formData, notes: e.target.value })}
                        />
                    </div>
                )}

                {editingJob && history.length > 1 && (
                    <div className="modal-history">
                        <div className="modal-history-title">Stage history</div>
                        <ol className="modal-history-list">
                            {history.map((event, index) => (
                                <li key={`${event.status}-${event.at}-${index}`}>
                                    <span className="modal-history-status">{statusLabel(event.status)}</span>
                                    <span className="modal-history-date">{formatShortDate(event.at)}</span>
                                </li>
                            ))}
                        </ol>
                    </div>
                )}

                <div className="modal-footer">
                    {editingJob ? (
                        <button className="btn-delete" onClick={() => onDelete(editingJob.id)}>Delete</button>
                    ) : <span />}
                    <div className="group">
                        <button className="btn-cancel" onClick={onClose}>Cancel</button>
                        <button className="btn-save" onClick={handleSave}>Save</button>
                    </div>
                </div>
            </div>
        </Modal>
    );
};
