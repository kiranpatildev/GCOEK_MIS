import { useEffect, useState } from 'react';
import { Link } from 'react-router-dom';
import {
  Activity, AlertCircle, BadgeCheck, ChevronLeft, ChevronRight, FileUp, Loader2, RefreshCw, Search,
} from 'lucide-react';
import academicApi from '../../api/academicApi';
import client from '../../api/client';
import PageHeader from '../../components/common/PageHeader';
import { fetchAllListPages } from '../../utils/listPages';
import './collegeAdmin.css';

const number = value => Number(value || 0).toLocaleString('en-IN');
const rupees = value => Number(value || 0).toLocaleString('en-IN', {
  style: 'currency', currency: 'INR', minimumFractionDigits: 0, maximumFractionDigits: 0,
});

const studentMetrics = [
  { key: 'students', label: 'Total students' },
  { key: 'admitted', label: 'Admitted in fee year' },
  { key: 'locked', label: 'Profiles locked' },
  { key: 'unlocked', label: 'Profiles unlocked' },
];

const financeMetrics = [
  { key: 'paid', label: 'Fees paid' },
  { key: 'unpaid', label: 'Fees not paid' },
  { key: 'assessed', label: 'Fees set' },
  { key: 'unassessed', label: 'Fees not set' },
];

const activityLabel = item => {
  if (item.target_type === 'User') return 'Password reset';
  if (item.target_type === 'Student') return 'Profile unlocked';
  if (item.target_type === 'Division') return 'Class teacher updated';
  return item.action === 'ROLE_REVOKE' ? 'Role revoked' : 'Role assigned';
};

function ReportCard({ title, description, action, className = '', children }) {
  return <section className={`overview-card${className ? ' ' + className : ''}`}>
    <div className="overview-card-head">
      <div>
        <h2>{title}</h2>
        {description && <p>{description}</p>}
      </div>
      {action}
    </div>
    <div className="overview-card-body">{children}</div>
  </section>;
}

function MetricGroup({ title, description, metrics, totals, ready, children }) {
  return <ReportCard title={title} description={description} className="overview-stat-card">
    <div className="overview-metrics">
      {metrics.map(({ key, label }) => (
        <div key={key} className="overview-metric">
          <span className="overview-metric-label">{label}</span>
          <strong key={ready ? `${key}-${totals[key]}` : `${key}-empty`} className="overview-metric-value">
            {ready ? number(totals[key]) : '—'}
          </strong>
        </div>
      ))}
    </div>
    {children}
  </ReportCard>;
}

function useReport(path, filters, enabled = true, revision = 0) {
  const query = new URLSearchParams(Object.entries(filters).filter(([, value]) => value !== '')).toString();
  const url = path + '?' + query;
  const [result, setResult] = useState(null);
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    client.get(url, { signal: controller.signal }).then(({ data }) => {
      if (!controller.signal.aborted) setResult({ url, revision, data });
    }).catch(() => {
      if (!controller.signal.aborted) setResult({ url, revision, error: 'Could not load the report.' });
    });
    return () => controller.abort();
  }, [url, revision, enabled]);
  return result?.url === url && result.revision === revision ? result : {};
}

function UnpaidStudents({ year, department, level }) {
  const [query, setQuery] = useState('');
  const [search, setSearch] = useState('');
  const [assessment, setAssessment] = useState('');
  const [page, setPage] = useState(1);
  const { data, error } = useReport('/college/unpaid/', {
    academic_year_id: year, department_id: department, year_level: level, assessment, search, page, page_size: 25,
  });
  return <ReportCard
    title="Students who have not paid in full"
    description="Search the selected year, branch and class year. Includes students with no fee receipt yet."
    action={data ? <span className="overview-count-pill">{number(data.count)} students</span> : null}
  >
    <form className="unpaid-filters" onSubmit={e => { e.preventDefault(); setSearch(query.trim()); setPage(1); }}>
      <label className="overview-field">
        <span>Search student</span>
        <div className="overview-input-with-icon">
          <Search size={15} />
          <input className="edvana-input" value={query} onChange={e => setQuery(e.target.value)}
            placeholder="Name, enrollment or application number" />
        </div>
      </label>
      <label className="overview-field">
        <span>Fee assessment</span>
        <select className="edvana-input" value={assessment}
          onChange={e => { setAssessment(e.target.value); setPage(1); }}>
          <option value="">All unpaid students</option>
          <option value="set">Fees set</option>
          <option value="unset">Fees not set</option>
        </select>
      </label>
      <button className="edvana-btn edvana-btn-primary" type="submit">Search</button>
    </form>

    {error ? <div className="overview-alert" role="alert"><AlertCircle size={16} /><span>{error}</span></div>
      : !data ? <div className="overview-loading"><Loader2 size={18} className="animate-spin" /> Loading students…</div>
        : data.results.length === 0 ? <div className="overview-empty">
          <BadgeCheck size={22} />
          <strong>No matching students</strong>
          <span>Everyone in this selection has paid in full, or no student matches the search.</span>
        </div> : <>
          <div className="overview-table-wrap">
            <table className="overview-table">
              <thead><tr>
                <th>Student</th><th>Enrollment / application</th><th>Branch</th><th className="num">Assessed fee</th>
              </tr></thead>
              <tbody>{data.results.map(s => <tr key={s.id}>
                <td><Link className="overview-link" to={'/students/' + s.id}>{s.display_name}</Link></td>
                <td className="mono">{s.enrollment_no || s.application_id || '—'}</td>
                <td>{s.branch || <span className="overview-muted">Unassigned</span>}</td>
                <td className="num">{s.fee == null ? <span className="overview-badge warning">Not set</span> : rupees(s.fee)}</td>
              </tr>)}</tbody>
            </table>
          </div>
          <div className="overview-pagination">
            <span>Page {page}{data.count ? ` · ${number(data.count)} total` : ''}</span>
            <div>
              <button type="button" className="edvana-btn edvana-btn-outline edvana-btn-sm"
                disabled={!data.previous} onClick={() => setPage(page - 1)}>
                <ChevronLeft size={14} /> Previous
              </button>
              <button type="button" className="edvana-btn edvana-btn-outline edvana-btn-sm"
                disabled={!data.next} onClick={() => setPage(page + 1)}>
                Next <ChevronRight size={14} />
              </button>
            </div>
          </div>
        </>}
  </ReportCard>;
}

export default function CollegeOverviewPage() {
  const [years, setYears] = useState([]);
  const [departments, setDepartments] = useState([]);
  const [year, setYear] = useState('');
  const [department, setDepartment] = useState('');
  const [level, setLevel] = useState('');
  const [filterError, setError] = useState('');
  const [retry, setRetry] = useState(0);
  useEffect(() => {
    let current = true;
    Promise.all([fetchAllListPages(academicApi.getAcademicYears), fetchAllListPages(academicApi.getDepartments)])
      .then(([y, d]) => {
        if (!current) return;
        if (y.incomplete || d.incomplete) throw new Error('Could not load dashboard filters.');
        setYears(y.results); setDepartments(d.results);
        if (!y.results.length) throw new Error('Configure an academic year to view college statistics.');
        setYear(prev => prev || (y.results.find(item => item.is_current) || y.results[0]).id);
      }).catch(err => { if (current) setError(err.message); });
    return () => { current = false; };
  }, [retry]);
  const { data, error: reportError } = useReport('/college/overview/', {
    academic_year_id: year, department_id: department, year_level: level,
  }, Boolean(year), retry);
  const error = filterError || reportError;
  const totals = data?.totals;
  const totalAttention = data ? data.imports.reduce((sum, item) =>
    sum + item.invalid_rows + item.failed_rows + item.conflict_rows, 0) : 0;

  function refresh() {
    setError('');
    setRetry(value => value + 1);
  }

  return <>
    <PageHeader
      breadcrumbs={[
        { label: 'Home', to: '/dashboard' },
        { label: 'College Administration' },
        { label: 'Overview' },
      ]}
      title="College Overview"
      subtitle="Current student roster and fees for the selected academic year."
      actions={<button type="button" className="overview-banner-btn" onClick={refresh}>
        <RefreshCw size={15} /> Refresh
      </button>}
    />
    <main className="edvana-banner-overlap college-panel">
      <div className="overview-metric-grid">
        <MetricGroup title="Student overview" description="Roster for the selected year."
          metrics={studentMetrics} totals={totals} ready={Boolean(data)} />
        <MetricGroup title="Finance overview" description="Fees assessed and collected for the selected year."
          metrics={financeMetrics} totals={totals} ready={Boolean(data)}>
          <div className="overview-money-strip">
            <div>
              <span>Collected</span>
              <strong key={data ? `collected-${totals.collected}` : 'collected-empty'}>
                {data ? rupees(totals.collected) : '—'}
              </strong>
            </div>
            <div>
              <span>Still due</span>
              <strong key={data ? `due-${totals.due}` : 'due-empty'} className="due">
                {data ? rupees(totals.due) : '—'}
              </strong>
            </div>
          </div>
        </MetricGroup>
      </div>

      <ReportCard title="Report filters"
        description="Choose the fee and admission year, then narrow the roster by branch or class year.">
        <div className="overview-filter-grid">
          <label className="overview-field">
            <span>Fee and admission year</span>
            <select className="edvana-input" value={year} onChange={e => setYear(e.target.value)}>
              {years.map(item => <option key={item.id} value={item.id}>{item.code}</option>)}
            </select>
          </label>
          <label className="overview-field">
            <span>Branch</span>
            <select className="edvana-input" value={department} onChange={e => setDepartment(e.target.value)}>
              <option value="">All branches</option>
              {departments.map(item => <option key={item.id} value={item.id}>{item.name}</option>)}
            </select>
          </label>
          <label className="overview-field">
            <span>Current class year</span>
            <select className="edvana-input" value={level} onChange={e => setLevel(e.target.value)}>
              <option value="">All class years</option>
              {[1, 2, 3, 4].map(value => <option key={value} value={value}>Year {value}</option>)}
            </select>
          </label>
        </div>
      </ReportCard>

      {error ? <div className="overview-alert" role="alert">
        <AlertCircle size={16} />
        <span>{error}</span>
        <button type="button" className="edvana-btn edvana-btn-outline edvana-btn-sm" onClick={refresh}>Retry</button>
      </div>
        : !data ? <div className="overview-loading"><Loader2 size={18} className="animate-spin" /> Loading college overview…</div>
          : <>
            <ReportCard title="Branch breakdown"
              description="One row per branch, plus students not yet placed in a branch.">
              {data.branches.length === 0 ? <div className="overview-empty">
                <strong>No students found</strong><span>Try another year or branch filter.</span>
              </div> : <div className="overview-table-wrap">
                <table className="overview-table">
                  <thead><tr>
                    <th>Branch</th><th className="num">Students</th><th className="num">Admissions</th>
                    <th className="num">Paid</th><th className="num">Not paid</th><th className="num">Fees set</th>
                    <th className="num">Not set</th><th className="num">Collected</th><th className="num">Still due</th>
                  </tr></thead>
                  <tbody>{data.branches.map(branch => <tr key={branch.branch || 'unassigned'}>
                    <th scope="row">{branch.branch ? <span className="overview-branch-code">{branch.branch}</span>
                      : <span className="overview-muted">Unassigned</span>}</th>
                    {['students', 'admitted', 'paid', 'unpaid', 'assessed', 'unassessed'].map(key =>
                      <td key={key} className="num">{number(branch[key])}</td>)}
                    <td className="num">{rupees(branch.collected)}</td>
                    <td className="num">{rupees(branch.due)}</td>
                  </tr>)}</tbody>
                  <tfoot><tr>
                    <th scope="row">All branches</th>
                    {['students', 'admitted', 'paid', 'unpaid', 'assessed', 'unassessed'].map(key =>
                      <td key={key} className="num">{number(totals[key])}</td>)}
                    <td className="num">{rupees(totals.collected)}</td>
                    <td className="num">{rupees(totals.due)}</td>
                  </tr></tfoot>
                </table>
              </div>}
            </ReportCard>

            <UnpaidStudents key={[year, department, level].join('/')} year={year} department={department} level={level} />

            <div className="overview-lower-grid">
              <ReportCard title="Class assignments"
                description="Placement and staffing gaps that need attention.">
                <dl className="overview-detail-list">
                  <div className="overview-detail-row">
                    <dt>Students without a class</dt><dd>{number(totals.unplaced)}</dd>
                  </div>
                  <div className="overview-detail-row">
                    <dt>Classes without a Class Teacher</dt><dd>{number(data.classes_without_teacher)}</dd>
                  </div>
                </dl>
                <div className="overview-assignment-footer">
                  <span className="overview-detail-footer-label">Branches without an HOD</span>
                  {data.missing_hods.length
                    ? <div className="overview-chip-row">{data.missing_hods.map(code =>
                      <span key={code} className="overview-badge warning">{code}</span>)}</div>
                    : <span className="overview-badge success">All branches staffed</span>}
                  <Link className="overview-link overview-footer-link" to="/mark-eligible">
                    View promotion readiness →
                  </Link>
                </div>
              </ReportCard>

              <ReportCard title="Latest college imports"
                description="Recent admission files for the selected year."
                action={totalAttention > 0
                  ? <span className="overview-badge warning">{number(totalAttention)} need attention</span>
                  : null}>
                {data.imports.length === 0 ? <div className="overview-empty compact">
                  <FileUp size={20} /><strong>No imports recorded</strong>
                </div> : <ul className="overview-list">{data.imports.map((item, index) =>
                  <li key={index} className="overview-import-row">
                    <FileUp size={16} />
                    <div className="overview-import-main">
                      <strong title={item.file_name}>{item.file_name}</strong>
                      <span>{item.imported_rows} imported · {item.duplicate_rows} duplicates</span>
                    </div>
                    {item.invalid_rows + item.failed_rows + item.conflict_rows > 0
                      ? <span className="overview-badge warning">
                        {item.invalid_rows + item.failed_rows + item.conflict_rows} to fix
                      </span>
                      : <span className="overview-badge success">Clean</span>}
                  </li>)}</ul>}
              </ReportCard>

              <ReportCard title="Recent college admin actions"
                description="Latest unlocks, resets and role changes.">
                {data.activity.length === 0 ? <div className="overview-empty compact">
                  <Activity size={20} /><strong>No recent actions</strong>
                </div> : <ul className="overview-activity">{data.activity.map((item, index) =>
                  <li key={index}>
                    <span className="overview-activity-dot" />
                    <div>
                      <strong>{activityLabel(item)}</strong>
                      <span className="overview-activity-meta">
                        {item.target_display || item.target_type} · {item.actor_username}
                      </span>
                    </div>
                    <time>{new Date(item.timestamp).toLocaleString('en-IN', {
                      dateStyle: 'medium', timeStyle: 'short',
                    })}</time>
                  </li>)}</ul>}
              </ReportCard>
            </div>
          </>}
    </main>
  </>;
}
