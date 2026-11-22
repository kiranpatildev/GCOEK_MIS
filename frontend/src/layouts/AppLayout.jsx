import { useState, useEffect } from 'react';
import { NavLink, Outlet, useLocation } from 'react-router-dom';
import { useAuth } from '../context/AuthContext';
import TopHeader from '../components/common/TopHeader';
import studentApi from '../api/studentApi';
import {
  LayoutDashboard,
  Users,
  GraduationCap,
  BookOpen,
  Building2,
  Settings,
  Shield,
  CreditCard,
  FileText,
  UserCircle,
  LogOut,
  ClipboardList,
  BarChart3,
  FolderOpen,
  UserCog,
  ChevronRight,
  Mail,
  Award,
  Lock,
  IdCard,
} from 'lucide-react';

/**
 * Navigation structure matching exact institutional reference designs.
 */
const NAV_CONFIG = {
  STUDENT: {
    sections: [
      {
        label: 'STUDENT PORTAL',
        links: [
          { to: '/dashboard', label: 'Dashboard', icon: LayoutDashboard },
          { to: '/fees', label: 'Payment History', icon: CreditCard },
          { to: '/results', label: 'Results', icon: Award },
          { to: '/profile', label: 'View/Update Profile', icon: UserCircle, end: true },
          { to: '/profile/security', label: 'Security', icon: Lock },
        ],
      },
    ],
  },
  COLLEGE_ADMIN: {
    sections: [{
      label: 'COLLEGE ADMIN',
      links: [
        { to: '/dashboard', label: 'College Overview', icon: LayoutDashboard },
        { to: '/students', label: 'Student Directory', icon: Users },
        { to: '/college/id-card-export', label: 'ID Card Export', icon: IdCard },
        { to: '/department/students-admin', label: 'Change Password & Unlock Profile', icon: Lock },
        { to: '/college/faculty-roles', label: 'Faculty Roles', icon: UserCog },
        { to: '/department/classes', label: 'Class Management', icon: GraduationCap },
        { to: '/mark-eligible', label: 'Class Promotion', icon: ClipboardList },
        { to: '/admissions/import', label: 'Student Import', icon: FolderOpen },
        { to: '/profile/security', label: 'Account Security', icon: Shield },
      ],
    }],
  },
  ADMIN_HEAD: {
    sections: [
      {
        label: 'STUDENTS & ADMISSIONS',
        links: [
          { to: '/admissions/import', label: 'Government Excel Ingestion', icon: FolderOpen },
          { to: '/students', label: 'Student Directory & Filters', icon: Users },
          { to: '/college/id-card-export', label: 'ID Card Export', icon: IdCard },
          { to: '/classes', label: 'Class Divisions & Batches', icon: GraduationCap },
          { to: '/admin/audit', label: 'Verification Audit Trail', icon: ClipboardList },
          { to: '/admissions/import', label: 'Services & Requests', icon: FileText },
        ],
      },
      {
        label: 'FEES & FINANCE',
        links: [
          { to: '/finance/fee-config', label: 'Fee Head Configuration', icon: Settings },
          { to: '/finance/fee-desk', label: 'Fee Desk & Payment Ledger', icon: CreditCard },
          { to: '/finance/analytics', label: 'Fee & Admission Analytics', icon: BarChart3 },
        ],
      },
      {
        label: 'ACADEMIC & PROFILE',
        links: [
          { to: '/departments', label: 'Academic Structure', icon: Building2 },
          { to: '/schemes', label: 'Schemes & Subjects', icon: BookOpen },
          { to: '/profile', label: 'Profile', icon: UserCircle, end: true },
          { to: '/profile/security', label: 'Security', icon: Lock },
        ],
      },
    ],
  },
  FACULTY: {
    sections: [
      {
        label: 'FACULTY PORTAL',
        links: [
          { to: '/dashboard', label: 'Dashboard', icon: LayoutDashboard },
          { to: '/students', label: 'Student Directory', icon: Users },
          { to: '/departments', label: 'Academic Structure', icon: Building2 },
          { to: '/schemes', label: 'Schemes & Subjects', icon: BookOpen },
          { to: '/profile', label: 'Profile', icon: UserCircle, end: true },
          { to: '/profile/security', label: 'Security', icon: Lock },
        ],
      },
    ],
  },
  EMPLOYEE: {
    sections: [
      {
        label: 'EMPLOYEE PORTAL',
        links: [
          { to: '/dashboard', label: 'Dashboard', icon: LayoutDashboard },
          { to: '/departments', label: 'Academic Structure', icon: Building2 },
          { to: '/schemes', label: 'Schemes & Subjects', icon: BookOpen },
          { to: '/profile', label: 'Profile', icon: UserCircle, end: true },
          { to: '/profile/security', label: 'Security', icon: Lock },
        ],
      },
    ],
  },
  CLASS_TEACHER: {
    sections: [
      {
        label: 'CLASS TEACHER PORTAL',
        links: [
          { to: '/dashboard', label: 'Dashboard', icon: LayoutDashboard },
          { to: '/my-class', label: 'My Class Roster', icon: GraduationCap },
          { to: '/students', label: 'Student Directory', icon: Users },
          { to: '/mark-eligible', label: 'Mark Student Eligibility', icon: ClipboardList },
          { to: '/eligibility', label: 'Result Verification (Paused)', icon: ClipboardList },
          { to: '/departments', label: 'Academic Structure', icon: Building2 },
          { to: '/schemes', label: 'Schemes & Subjects', icon: BookOpen },
          { to: '/profile', label: 'Profile', icon: UserCircle, end: true },
          { to: '/profile/security', label: 'Security', icon: Lock },
        ],
      },
    ],
  },
  HOD: {
    sections: [
      {
        label: 'DEPARTMENT GOVERNANCE',
        links: [
          { to: '/dashboard', label: 'Department Dashboard', icon: LayoutDashboard },
          { to: '/department/students', label: 'Student Directory', icon: Users },
          { to: '/department/students-admin', label: 'Student Account Admin', icon: UserCog },
          { to: '/department/id-card-export', label: 'ID Card Export', icon: IdCard },
          { to: '/department/classes', label: 'Classes & Divisions', icon: GraduationCap },
          { to: '/mark-eligible', label: 'Mark Student Eligibility', icon: ClipboardList },
          { to: '/eligibility', label: 'Result Verification (Paused)', icon: ClipboardList },
          { to: '/departments', label: 'Academic Structure', icon: Building2 },
          { to: '/schemes', label: 'Schemes & Subjects', icon: BookOpen },
          { to: '/profile', label: 'Profile', icon: UserCircle, end: true },
          { to: '/profile/security', label: 'Security', icon: Lock },
        ],
      },
    ],
  },
  ACCOUNTANT: {
    sections: [
      {
        label: 'FEES & FINANCE',
        links: [
          { to: '/dashboard', label: 'Dashboard', icon: LayoutDashboard },
          { to: '/finance/fee-desk', label: 'Candidate Ledger & Fee Desk', icon: CreditCard },
          { to: '/finance/analytics', label: 'Fee Analytics', icon: BarChart3 },
        ],
      },
      {
        label: 'STUDENTS & ACADEMIC',
        links: [
          { to: '/students', label: 'Student Directory', icon: Users },
          { to: '/departments', label: 'Academic Structure', icon: Building2 },
          { to: '/schemes', label: 'Schemes & Subjects', icon: BookOpen },
          { to: '/profile', label: 'Profile', icon: UserCircle, end: true },
          { to: '/profile/security', label: 'Security', icon: Lock },
        ],
      },
    ],
  },
  SYSADMIN: {
    sections: [
      {
        label: 'ADMINISTRATION',
        links: [
          { to: '/dashboard', label: 'Dashboard', icon: LayoutDashboard },
          { to: '/admin/users', label: 'Users & Roles', icon: Users },
          { to: '/admin/faculty', label: 'Faculty Directory', icon: UserCog },
          { to: '/admin/audit', label: 'Audit & Access Trail', icon: Shield },
        ],
      },
      {
        label: 'ACADEMIC CONFIGURATION',
        links: [
          { to: '/admin/departments', label: 'Academic Structure', icon: Building2 },
          { to: '/admin/schemes', label: 'Schemes & Subjects', icon: BookOpen },
          { to: '/profile', label: 'Profile', icon: UserCircle, end: true },
          { to: '/profile/security', label: 'Security', icon: Lock },
        ],
      },
    ],
  },
};

function getNavRole(activeRole, user) {
  // Priority order — HOD / CLASS_TEACHER users also hold a base FACULTY
  // assignment, so always pick the highest-privilege active role instead
  // of relying on array order from /auth/me/ (which is -assigned_at).
  const ROLE_PRIORITY = [
    'SYSADMIN',
    'COLLEGE_ADMIN',
    'ADMIN_HEAD',
    'HOD',
    'CLASS_TEACHER',
    'ACCOUNTANT',
    'FACULTY',
    'EMPLOYEE',
    'STUDENT',
  ];
  const activeCodenames = new Set(
    (user?.roles || []).filter((r) => r.status === 'ACTIVE').map((r) => r.codename)
  );
  if (activeRole?.codename) activeCodenames.add(activeRole.codename);
  for (const codename of ROLE_PRIORITY) {
    if (activeCodenames.has(codename) && NAV_CONFIG[codename]) return codename;
  }
  return user?.user_type || 'STUDENT';
}

export default function AppLayout() {
  const { user, logout, activeRole } = useAuth();
  const [sidebarOpen, setSidebarOpen] = useState(false);
  const location = useLocation();

  const navRole = getNavRole(activeRole, user);
  const navConfig = NAV_CONFIG[navRole] || NAV_CONFIG.STUDENT;

  // Compute initials (e.g. RK for Rohit Kumar or AH for Administrative Head)
  let initials = 'U';
  if (user?.first_name && user?.last_name) {
    initials = `${user.first_name[0]}${user.last_name[0]}`.toUpperCase();
  } else if (activeRole?.name) {
    const parts = activeRole.name.split(' ');
    initials = parts.length > 1
      ? `${parts[0][0]}${parts[1][0]}`.toUpperCase()
      : activeRole.name.slice(0, 2).toUpperCase();
  } else if (user?.username) {
    initials = user.username.slice(0, 2).toUpperCase();
  }

  const roleName = activeRole?.name || user?.user_type?.replace(/_/g, ' ') || 'User';
  
  // Format display name in uppercase as shown in reference
  const displayName = user?.first_name
    ? `${user.first_name} ${user.last_name || ''}`.trim().toUpperCase()
    : (activeRole?.name || user?.username || 'USER').toUpperCase();

  // Email: prefer student profile email (editable in View/Update Profile),
  // fall back to auth session email. Never synthesized. Show '-' when empty.
  const [profileEmail, setProfileEmail] = useState('');
  useEffect(() => {
    let ignore = false;
    async function loadStudentEmail() {
      if (!user) {
        if (!ignore) setProfileEmail('');
        return;
      }
      const isStudent =
        (user.roles || []).some((r) => r.codename === 'STUDENT' && r.status === 'ACTIVE') ||
        user.user_type === 'STUDENT';
      if (!isStudent) {
        if (!ignore) setProfileEmail('');
        return;
      }
      try {
        const res = await studentApi.getMyProfile();
        if (!ignore) setProfileEmail(res.data?.personal_details?.student_email || '');
      } catch {
        if (!ignore) setProfileEmail('');
      }
    }
    loadStudentEmail();
    return () => {
      ignore = true;
    };
  }, [user?.id, user?.email, user?.user_type]);

  const userEmail = (profileEmail || user?.email || '').trim() || '-';

  const handleLogout = async () => {
    await logout();
  };

  return (
    <div className="app-shell">
      {/* Institutional Top Header */}
      <TopHeader
        onToggleSidebar={() => setSidebarOpen(!sidebarOpen)}
        user={user}
        activeRole={activeRole}
      />

      <div className="app-layout">
        {/* Sidebar overlay for mobile */}
        {sidebarOpen && (
          <div
            onClick={() => setSidebarOpen(false)}
            style={{
              position: 'fixed',
              inset: 0,
              background: 'rgba(15, 23, 42, 0.45)',
              zIndex: 39,
              backdropFilter: 'blur(2px)',
            }}
          />
        )}

        {/* Sidebar matching screenshots */}
        <aside className={`app-sidebar ${sidebarOpen ? 'open' : ''}`}>
          {/* User Profile Card Section in Sidebar (Exact match to Screenshots) */}
          <div className="app-sidebar-profile">
            <div className="app-sidebar-profile-avatar">{initials}</div>
            <div className="app-sidebar-profile-name">{displayName}</div>
            <div className="app-sidebar-profile-role">{roleName}</div>
            <div className="app-sidebar-profile-id">ID: {user?.username || '—'}</div>
            
            <div className="app-sidebar-profile-status">
              <span className="app-sidebar-profile-status-dot" />
              <span>Active</span>
            </div>

            <div className="app-sidebar-profile-email" title={userEmail}>
              <Mail size={13} style={{ opacity: 0.7, flexShrink: 0 }} />
              <span style={{ overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap', maxWidth: '180px' }}>{userEmail}</span>
            </div>
          </div>

          {/* Navigation Links */}
          <nav className="app-sidebar-nav">
            {navConfig.sections.map((section, sIdx) => (
              <div className="app-sidebar-section" key={sIdx}>
                <div className="app-sidebar-section-label">{section.label}</div>
                {section.links.map((link, lIdx) => (
                  <NavLink
                    key={`${link.to}-${lIdx}`}
                    to={link.to}
                    end={Boolean(link.end)}
                    className={({ isActive }) =>
                      `app-sidebar-link ${isActive ? 'active' : ''}`
                    }
                    onClick={() => setSidebarOpen(false)}
                  >
                    <link.icon size={18} />
                    <span style={{ flex: 1 }}>{link.label}</span>
                    {link.hasArrow && (
                      <ChevronRight size={14} style={{ opacity: 0.5 }} />
                    )}
                  </NavLink>
                ))}
              </div>
            ))}
          </nav>

          {/* Sidebar Footer with Logout Button */}
          <div className="app-sidebar-footer">
            <button
              onClick={handleLogout}
              className="app-sidebar-logout-btn"
              title="Sign out of your account"
            >
              <LogOut size={16} />
              <span>Sign Out</span>
            </button>
          </div>
        </aside>

        {/* Main Content Area */}
        <main className="app-main">
          <div className="app-page-content page-transition" key={location.pathname}>
            <Outlet />
          </div>

          {/* Institutional Footer */}
          <footer className="app-footer">
            <span className="app-footer-left">Design & Developed by Space Monkeys</span>
            <span className="app-footer-right">© 2026. All rights reserved.</span>
          </footer>
        </main>
      </div>
    </div>
  );
}
