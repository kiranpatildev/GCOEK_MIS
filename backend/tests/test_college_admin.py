from datetime import date, timedelta

from django.utils import timezone
from decimal import Decimal

import pytest
from rest_framework.test import APIClient

from apps.academic_structure.models import AcademicYear, Division, Semester
from apps.audit.models import AuditLog
from apps.authentication.models import Role, RoleAssignment, User
from apps.faculty.models import Faculty
from apps.finance.models import PaymentLedger, StudentFeeAssessment
from apps.results.models import EligibilityVerification
from apps.students.models import Student, StudentEnrollment
from tests.test_hod_student_admin import hod_setup


@pytest.fixture
def college(hod_setup):
    client = APIClient()
    user = User.objects.create(username='college.operations', user_type='FACULTY')
    role = Role.objects.get(codename='COLLEGE_ADMIN')
    client.force_authenticate(hod_setup['sys_user'])
    result = client.post('/api/v1/auth/role-assignments/', {'user': user.pk, 'role': role.pk})
    assert result.status_code == 201, result.data
    client.force_authenticate(user)
    return client, user, hod_setup


def test_overview_uses_one_student_per_fee_year_and_includes_unplaced(college):
    client, _, data = college
    year = data['year']
    older = AcademicYear.objects.create(code='2042-43', start_date=date(2042, 7, 1), end_date=date(2043, 6, 30))
    a, b = data['student_a'], data['student_b']
    a.profile_locked = True
    a.admission_year = year
    a.save()
    Student.objects.create(application_id='APP-UNPLACED', first_name='New', last_name='Admission')
    StudentFeeAssessment.objects.create(student=a, academic_year=year, total_fee=200)
    StudentFeeAssessment.objects.create(student=b, academic_year=year, total_fee=100)
    for student, fee_year, amount in [(a, year, 200), (b, year, 40), (b, older, 100)]:
        PaymentLedger.objects.create(student=student, academic_year=fee_year, amount_paid=Decimal(amount),
                                     total_fee_due=Decimal(200 if student == a else 100), payment_date=date.today(),
                                     receipt_no=f'{student.pk}-{fee_year.code}')
    res = client.get('/api/v1/college/overview/', {'academic_year_id': year.pk})
    assert res.status_code == 200, res.data
    assert res.data['totals'] == dict(students=3, admitted=1, unplaced=1, locked=1, unlocked=2,
                                      assessed=2, unassessed=1, paid=1, unpaid=2, collected=240, due=60)
    assert len(res.data['branches']) == 3
    for filters, expected in [({}, 2), ({'assessment': 'unset'}, 1),
                              ({'assessment': 'set', 'department_id': data['dept_b'].pk}, 1),
                              ({'search': a.application_id}, 0)]:
        res = client.get('/api/v1/college/unpaid/', {'academic_year_id': year.pk, **filters})
        assert res.status_code == 200 and res.data['count'] == expected
    assert client.get('/api/v1/college/overview/', {'department_id': 'invalid'}).status_code == 400
    assert client.get('/api/v1/college/overview/', {'department_id': data['dept_b'].pk}).data['totals']['paid'] == 0
    assert client.get('/api/v1/college/overview/', {'academic_year_id': older.pk}).data['totals']['paid'] == 1


def test_accounts_import_and_role_boundaries(college):
    client, actor, data = college
    b = data['student_b']
    b.profile_locked = True
    b.save()
    base = f'/api/v1/students/{b.pk}/'
    assert client.get('/api/v1/students/', {'academic_year_id': data['year'].pk}).data['count'] == 2
    assert client.get(base).status_code == 200
    assert client.post(base + 'unlock/', {'reason': 'Correct the address'}).status_code == 200
    assert client.post(base + 'reset-password/', {'new_password': 'Temporary!357916', 'reason': 'Student requested a reset'}).status_code == 200
    b.user.refresh_from_db()
    assert b.user.must_change_password and b.user.check_password('Temporary!357916')
    assert AuditLog.objects.filter(actor=actor, action='PASSWORD_CHANGE').exists()
    assert client.get('/api/v1/admissions/batches/').status_code == 200
    assert client.post('/api/v1/admissions/batches/upload/', {}).status_code == 400
    assert client.get('/api/v1/auth/users/').status_code == 403
    assert client.post('/api/v1/auth/role-assignments/', {'user': actor.pk, 'role': Role.objects.get(codename='SYSADMIN').pk}).status_code == 403
    assert client.post('/api/v1/academic/departments/', {'name': 'Other', 'code': 'OTH'}).status_code == 403
    res = client.post('/api/v1/finance/assessments/', {
        'student': str(b.pk), 'academic_year': str(data['year'].pk),
        'total_fee': '100', 'fee_breakdown': {'Tuition': '100'},
    }, format='json')
    assert res.status_code == 403, res.data
    assert not StudentFeeAssessment.objects.exists()
    assigned = RoleAssignment.objects.filter(user=actor)
    assigned.update(expires_at=timezone.now() - timedelta(minutes=1))
    assert client.get('/api/v1/college/overview/').status_code == 403
    assert client.get('/api/v1/auth/me/').data['roles'] == []
    assigned.update(expires_at=None, status='REVOKED')
    assert client.get('/api/v1/college/overview/').status_code == 403
    assert client.get(base).status_code in (403, 404)
    client.force_authenticate(data['hod_user'])
    assert client.get('/api/v1/college/unpaid/').status_code == 403
    assert client.post(base + 'reset-password/', {'reason': 'another department'}).status_code == 403


def test_faculty_assignments_and_class_promotion_gates(college):
    client, _, data = college
    teacher = data['hod_user']
    Faculty.objects.create(user=teacher, department=data['dept_a'], first_name='Teaching', last_name='Member',
                           employee_code='TEACH1', official_email='teach1@example.edu', date_of_joining=date.today())
    dept = data['dept_b']
    hod_url = '/api/v1/auth/role-assignments/department-hods/'
    def hod(user_id):
        return client.post(hod_url, {'assignments': [{'department_id': str(dept.pk), 'user_id': user_id}]}, format='json')
    users = client.get(hod_url, {'faculty_only': 'true'}).data['faculty_users']
    assert [str(p['id']) for p in users] == [str(teacher.pk)]
    Role.objects.get_or_create(codename='FACULTY', defaults={'name': 'Faculty Member'})
    membership = '/api/v1/auth/role-assignments/faculty-membership/'
    for enabled in [True, True, False]:
        assert client.post(membership, {'user_id': teacher.pk, 'enabled': enabled}, format='json').status_code == 200
        assert RoleAssignment.objects.filter(user=teacher, role__codename='FACULTY', status='ACTIVE').count() == int(enabled)
    assert hod(str(data['student_a'].user_id)).status_code == 400
    assert hod(str(teacher.pk)).status_code == 200
    assert hod(str(teacher.pk)).status_code == 200
    assert RoleAssignment.objects.filter(role__codename='HOD', department_id=dept.pk, status='ACTIVE').count() == 1
    assert hod(None).status_code == 200
    assert not RoleAssignment.objects.filter(role__codename='HOD', department_id=dept.pk, status='ACTIVE').exists()

    Role.objects.get_or_create(codename='CLASS_TEACHER', defaults={'name': 'Class Teacher'})
    sem = Semester.objects.create(number=2, year_level=1, term_type='EVEN')
    Semester.objects.create(number=3, year_level=2, term_type='ODD')
    divs = '/api/v1/academic/divisions/'
    res = client.post(divs, {'department': dept.pk, 'semester': sem.pk, 'academic_year': data['year'].pk,
                             'name': 'Q', 'class_teacher': teacher.pk})
    assert res.status_code == 201, res.data
    div = Division.objects.get(pk=res.data['id'])
    assert div.class_teacher_id == teacher.pk
    assert client.patch(f'{divs}{div.pk}/', {'class_teacher': data['student_a'].user_id}, format='json').status_code == 400
    assert client.patch(f'{divs}{div.pk}/', {'class_teacher': None}, format='json').status_code == 200
    assert not RoleAssignment.objects.filter(division_id=div.pk, status='ACTIVE').exists()
    student = data['student_b']
    StudentEnrollment.objects.filter(student=student, is_current=True).update(semester=sem, division=None)
    assert client.post(f'{divs}{div.pk}/assign-students/', {'student_ids': [str(student.pk)]}, format='json').data['moved'] == [str(student.pk)]
    promote = f'{divs}{div.pk}/promote-class/'
    assert client.post(promote, {'dry_run': True}, format='json').data['blocked'] == 1
    assert client.post(promote, {}, format='json').status_code == 400
    div.refresh_from_db()
    assert div.semester_id == sem.pk
    target = Semester.objects.get(number=3)
    EligibilityVerification.objects.create(student=student, department=dept, academic_year=data['year'],
                                          target_semester=target, class_teacher_status='APPROVED',
                                          hod_status='APPROVED', final_eligible=True)
    assert client.post(promote, {'dry_run': True}, format='json').data['fees_pending_count'] == 1
    PaymentLedger.objects.create(student=student, academic_year=data['year'], receipt_no='college-promotion',
                                 total_fee_due=Decimal(100), amount_paid=Decimal(100), payment_date=date.today())
    result = client.post(promote, {}, format='json')
    assert result.status_code == 200 and result.data['promoted'] == [str(student.pk)]
    assert student.enrollments.get(is_current=True).semester_id == target.pk
    assert client.post(promote, {}, format='json').status_code == 400
