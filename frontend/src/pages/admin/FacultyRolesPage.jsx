import { useEffect, useState } from 'react';
import { BadgeCheck, Info, Loader2, UserCog, Users } from 'lucide-react';
import academicApi from '../../api/academicApi';
import adminApi from '../../api/adminApi';
import facultyApi from '../../api/facultyApi';
import PageHeader from '../../components/common/PageHeader';
import { fetchAllListPages } from '../../utils/listPages';
import './collegeAdmin.css';

const roles = { HOD: 'Head of Department', CLASS_TEACHER: 'Class Teacher', FACULTY: 'Faculty',
  PRIMARY_FACULTY: 'Primary course instructor', CO_FACULTY: 'Co-instructor', LAB_INSTRUCTOR: 'Lab instructor' };

const roleHelp = {
  HOD: 'One HOD per department. Assigning a new HOD replaces the current one.',
  CLASS_TEACHER: 'One class teacher per class. Assigning a new teacher replaces the current one.',
  FACULTY: 'Grants the base faculty role used for teaching assignments and subject access.',
  PRIMARY_FACULTY: 'Main instructor for the selected subject in this class.',
  CO_FACULTY: 'Additional instructor who shares the selected subject.',
  LAB_INSTRUCTOR: 'Lab-only instructor for the selected subject.',
};

export default function FacultyRolesPage() {
  const [directoryResult, setDirectory] = useState(null);
  const [divisions, setDivisions] = useState([]);
  const [role, setRole] = useState('HOD');
  const [department, setDepartment] = useState('');
  const [division, setDivision] = useState('');
  const [subject, setSubject] = useState('');
  const [slotResult, setSlots] = useState(null);
  const [search, setSearch] = useState('');
  const [userId, setUserId] = useState('');
  const [revision, setRevision] = useState(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const isCourse = ['PRIMARY_FACULTY', 'CO_FACULTY', 'LAB_INSTRUCTOR'].includes(role);
  useEffect(() => {
    let active = true;
    Promise.all([adminApi.getDepartmentHODs({ faculty_only: true }), fetchAllListPages(academicApi.getDivisions)])
      .then(([res, classes]) => {
        if (!active) return;
        if (classes.incomplete) throw new Error();
        setDirectory({ revision, data: res.data }); setDivisions(classes.results);
      }).catch(() => { if (active) setError('Could not load faculty assignments.'); });
    return () => { active = false; };
  }, [revision]);
  useEffect(() => {
    if (!division || !isCourse) return;
    let active = true;
    Promise.all([academicApi.getDivisionSubjects(division),
      fetchAllListPages(facultyApi.getAssignments, { division_id: division, is_active: true })])
      .then(([res, assignments]) => {
        if (!active) return;
        if (assignments.incomplete) throw new Error();
        setSlots({ revision, division, subjects: res.data.subjects, assignments: assignments.results });
      }).catch(() => { if (active) setError('Could not load class subjects.'); });
    return () => { active = false; };
  }, [division, isCourse, revision]);

  const directory = directoryResult?.revision === revision ? directoryResult.data : null;
  const slots = slotResult?.division === division && slotResult.revision === revision ? slotResult : null;
  const people = directory?.faculty_users || [];
  const person = people.find(p => p.id === userId);
  const dept = directory?.departments.find(d => d.department_id === department);
  const cls = divisions.find(d => d.id === division);
  const course = slots?.subjects.find(s => s.id === subject);
  const holder = slots?.assignments.find(a => course && a.subject_code === course.course_code &&
    (a.role === 'LAB_INSTRUCTOR') === (role === 'LAB_INSTRUCTOR'));
  const assignedTeacher = holder && (holder.faculty_name ||
    people.find(p => p.faculty_id === holder.faculty)?.display_name || 'Assigned faculty member');
  const current = role === 'HOD' ? dept?.hod_username : role === 'CLASS_TEACHER' ? cls?.class_teacher_name :
    role === 'FACULTY' ? (person?.has_faculty_role ? person.username : null) : assignedTeacher;
  const validScope = role === 'FACULTY' ? !!person : role === 'HOD' ? !!dept : isCourse ? !!course : !!cls;
  const scopeLabel = role === 'HOD'
    ? (dept ? `${dept.department_name} (${dept.department_code})` : '')
    : (isCourse || role === 'CLASS_TEACHER') && cls
      ? `${cls.class_code} · ${cls.academic_year_code}${isCourse && course ? ` · ${course.course_code}` : ''}`
      : '';

  async function save(remove) {
    setBusy(true); setError(''); setNotice('');
    try {
      if (role === 'HOD') await adminApi.saveDepartmentHODs([{ department_id: department, user_id: remove ? null : userId }]);
      else if (role === 'CLASS_TEACHER') await academicApi.updateDivision(division, { class_teacher: remove ? null : userId });
      else if (role === 'FACULTY') await adminApi.setFacultyMembership({ user_id: userId, enabled: !remove });
      else if (remove) await facultyApi.deactivateAssignment(holder.id, 'College Admin removed teaching assignment');
      else await facultyApi.createAssignment({ faculty: person.faculty_id, division, scheme_subject: subject, role });
      setNotice(remove ? 'Assignment removed.' : 'Assignment saved.');
      setRevision(n => n + 1);
    } catch (err) {
      const response = err.response?.data;
      setError(typeof response === 'object' && response ? Object.values(response).flat().join(' ') : 'Could not save assignment.');
    } finally {
      setBusy(false);
    }
  }
  return <>
    <PageHeader title="Faculty Roles" subtitle="Assign faculty to departments, classes and subjects." />
    <main className="edvana-banner-overlap college-panel">
      {error && <div className="faculty-alert" role="alert">
        <Info size={16} />
        <span>{error}</span>
        <button type="button" className="edvana-btn edvana-btn-outline edvana-btn-sm"
          onClick={() => { setError(''); setRevision(n => n + 1); }}>Reload</button>
      </div>}
      {notice && <div className="faculty-alert is-success" role="status">
        <BadgeCheck size={16} />
        <span>{notice}</span>
      </div>}
      {!directory ? !error && <p className="faculty-loading">
        <Loader2 size={18} className="animate-spin" /> Loading faculty assignments…
      </p> : <fieldset disabled={busy} className="faculty-role-card">
        <div className="faculty-role-header">
          <span className="faculty-role-icon"><UserCog size={20} /></span>
          <div>
            <h2>Assign a faculty role</h2>
            <p>Choose the role and its scope, then pick the faculty member. Changes apply immediately.</p>
          </div>
          <span className="faculty-scope-pill"><BadgeCheck size={14} /> College-wide access</span>
        </div>
        <div className="faculty-role-body">
          <section className="faculty-role-step">
            <div className="faculty-step-title"><span>1</span><h3>Role &amp; scope</h3></div>
            <div className="faculty-field-grid">
              <label className="faculty-field">
                <span>Role</span>
                <select className="edvana-input" value={role} onChange={e => setRole(e.target.value)}>
                  {Object.entries(roles).map(([key, label]) => <option key={key} value={key}>{label}</option>)}
                </select>
              </label>
              {role !== 'FACULTY' && <label className="faculty-field">
                <span>Department</span>
                <select className="edvana-input" value={department}
                  onChange={e => { setDepartment(e.target.value); setDivision(''); setSubject(''); }}>
                  <option value="">Select department</option>
                  {directory.departments.map(d =>
                    <option key={d.department_id} value={d.department_id}>{d.department_name}</option>)}
                </select>
              </label>}
              {(role === 'CLASS_TEACHER' || isCourse) && <label className="faculty-field">
                <span>Class</span>
                <select className="edvana-input" value={division}
                  onChange={e => { setDivision(e.target.value); setSubject(''); }}>
                  <option value="">Select class</option>
                  {divisions.filter(d => d.department === department && d.is_active).map(d =>
                    <option key={d.id} value={d.id}>{d.class_code} · {d.academic_year_code}</option>)}
                </select>
              </label>}
              {isCourse && <label className="faculty-field">
                <span>Subject</span>
                <select className="edvana-input" value={subject} onChange={e => setSubject(e.target.value)}>
                  <option value="">Select subject</option>
                  {slots?.subjects.map(s =>
                    <option key={s.id} value={s.id}>{s.course_code} · {s.subject_title}</option>)}
                </select>
              </label>}
            </div>
            <p className="faculty-hint"><Info size={14} /> {roleHelp[role]}</p>
          </section>

          <section className="faculty-role-step">
            <div className="faculty-step-title"><span>2</span><h3>Faculty member</h3></div>
            <div className="faculty-field-grid">
              <label className="faculty-field">
                <span>Search</span>
                <input className="edvana-input" value={search} placeholder="Name or username"
                  onChange={e => { setSearch(e.target.value); setUserId(''); }} />
              </label>
              <label className="faculty-field">
                <span>Faculty member</span>
                <select className="edvana-input" value={userId} onChange={e => setUserId(e.target.value)}>
                  <option value="">Select faculty</option>
                  {people.filter(p => (p.display_name + ' ' + p.username)
                    .toLowerCase().includes(search.toLowerCase())).map(p =>
                      <option key={p.id} value={p.id}>{p.display_name} ({p.username})</option>)}
                </select>
              </label>
            </div>
          </section>

          <div className={`faculty-summary${current ? ' has-assignment' : ''}`}>
            <div className="faculty-summary-main">
              <span className="faculty-summary-label">Current assignment</span>
              <strong>{!validScope ? 'Select a role and scope to continue' : current || 'No one assigned yet'}</strong>
              {validScope && scopeLabel && <span className="faculty-summary-scope">{scopeLabel}</span>}
            </div>
            {person && <span className="faculty-person-pill"><Users size={14} /> {person.display_name}</span>}
          </div>

          {isCourse && holder && <p className="faculty-hint is-warning">
            <Info size={14} /> Remove the current subject assignment before assigning a replacement.
          </p>}

          <div className="faculty-actions">
            <p>Assignments are recorded in the audit trail.</p>
            <div className="faculty-action-buttons">
              <button type="button" className="edvana-btn edvana-btn-secondary"
                disabled={!validScope || !current} onClick={() => save(true)}>Remove assignment</button>
              <button type="button" className="edvana-btn edvana-btn-primary"
                disabled={!validScope || !person || (isCourse && !!holder)} onClick={() => save(false)}>
                {busy ? 'Saving…' : 'Assign role'}
              </button>
            </div>
          </div>
        </div>
      </fieldset>}
    </main>
  </>;
}
