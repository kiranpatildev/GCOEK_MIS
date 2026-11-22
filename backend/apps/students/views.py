"""
Views for Student domain.

Enforces:
- Scope-based query filtering for directories.
- HasScopeAccess object permission on profile retrieval to prevent IDOR / BOLA.
- Sensitive data reveal action protected by 'student.sensitive_reveal' permission with audit logging.
- Student self-profile endpoint /api/v1/students/me/.
"""
import re
import uuid
from django.db import models
from django.utils import timezone
from rest_framework import permissions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response

from apps.audit.models import AuditLog
from apps.audit.services import audit_log
from apps.common.encryption import decrypt_value, encrypt_value, require_encryption_for_write
from apps.authentication.permissions import (
    HasRolePermission,
    HasScopeAccess,
    get_user_scopes,
    user_has_permission,
    user_has_role,
)
from apps.students.models import (
    Student,
    StudentAadhaarDetail,
    StudentAddress,
    StudentBankAccount,
    StudentEnrollment,
)
from apps.students.serializers import (
    StudentListSerializer,
    StudentProfileSerializer,
)


class StudentDirectoryPagination(PageNumberPagination):
    page_size = 50
    page_size_query_param = 'page_size'
    max_page_size = 500


class IDCardFilters(serializers.Serializer):
    """Validated filters shared by the ID-card summary and export actions."""

    cohort = serializers.ChoiceField(choices=('FY', 'DSE', 'ALL'), required=False)
    department_id = serializers.UUIDField(required=False)
    export_status = serializers.ChoiceField(
        choices=('READY', 'PENDING', 'LOCKED_INCOMPLETE'), required=False)
    search = serializers.CharField(required=False, allow_blank=True, max_length=150)
    page = serializers.IntegerField(required=False, min_value=1)
    page_size = serializers.IntegerField(required=False, min_value=1, max_value=500)


# Canonical self-service blood groups. The student_personal_details column
# already exists (NOT NULL, default ''); students now complete it from their
# own profile page, so every self-service write must stay canonical so the
# stored value is report-ready ('A+', 'B-' ...) rather than free-form noise.
BLOOD_GROUP_CANONICAL = ('A+', 'A-', 'B+', 'B-', 'O+', 'O-', 'AB+', 'AB-')


def _canonical_blood_group(value):
    """
    Normalize free-form blood group spellings to the canonical ABO string.

    Accepts admission-import and historical variants such as 'A+', 'A POS',
    'A_POS', 'AB NEGATIVE', 'AB+VE', 'O NEG'. Blank input stays blank
    (meaning "not filled yet"). Returns the canonical code (e.g. 'O+'), or
    None when the text maps to no known group — the caller rejects the write
    instead of persisting junk. Bare group letters without a rhesus marker
    ('A', 'AB') are also rejected: every stored value must be unambiguous.
    """
    raw = str(value or '').strip().upper()
    if not raw:
        return ''
    compact = re.sub(r'[\s_]', '', raw)
    abo = None
    for candidate in ('AB', 'A', 'B', 'O'):
        if compact.startswith(candidate):
            abo = candidate
            break
    if not abo:
        return None
    tail = compact[len(abo):]
    if tail.startswith('+') or 'POS' in tail or 'PLUS' in tail:
        rhesus = '+'
    elif tail.startswith('-') or 'NEG' in tail or 'MINUS' in tail:
        rhesus = '-'
    else:
        return None
    return f'{abo}{rhesus}'


def _profile_lock_missing(student):
    """
    One-time lock completeness audit.

    A student may lock their profile only when every field they are
    responsible for is filled and every required document is uploaded.
    Mirrors the editable fields of the student profile UI: identity /
    admission data locked server-side (gender, caste, religion, nationality,
    mother_tongue, domicile_state) is never the student's responsibility and
    is intentionally excluded.

    Returns human-readable labels of everything still missing; an empty
    list means the profile is complete and may be locked.
    """

    def _blank(value):
        return not str(value or '').strip()

    missing = []

    # Personal details (create-on-first-edit row must exist with values).
    personal = getattr(student, 'personal_details', None)
    if personal is None:
        missing.append('Personal details (all fields)')
    else:
        for field_name, label in (
            ('date_of_birth', 'Date of Birth'),
            ('place_of_birth', 'Place of Birth'),
            ('student_email', 'Student Email'),
            ('student_mobile', 'Mobile No. Linked to Aadhaar'),
            ('blood_group', 'Blood Group'),
            ('abc_id', 'ABC ID'),
            ('marital_status', 'Marital Status'),
        ):
            if _blank(getattr(personal, field_name, None)):
                missing.append(label)

    # Guardians: father (name + parent mobile + annual income), mother name.
    father = student.guardians.filter(relationship='FATHER').first()
    if father is None or _blank(father.name):
        missing.append("Father's Name")
    if father is None or _blank(father.mobile):
        missing.append('Parent Mobile No.')
    if father is None or father.annual_income is None:
        missing.append("Parent's Annual Income")
    mother = student.guardians.filter(relationship='MOTHER').first()
    if mother is None or _blank(mother.name):
        missing.append("Mother's Name")

    # Address: permanent row preferred, any saved address row accepted.
    address = (
        student.addresses.filter(address_type='PERMANENT').first()
        or student.addresses.first()
    )
    if address is None:
        missing.extend(['Address', 'District', 'State', 'Pincode'])
    else:
        for field_name, label in (
            ('address_line_1', 'Address'),
            ('district', 'District'),
            ('state', 'State'),
            ('pincode', 'Pincode'),
        ):
            if _blank(getattr(address, field_name, None)):
                missing.append(label)

    # Aadhaar: encrypted (or at minimum masked) number + name.
    aadhaar = StudentAadhaarDetail.objects.filter(student=student).first()
    if aadhaar is None:
        missing.extend(['Aadhaar Number', 'Name As per Aadhaar'])
    else:
        if _blank(aadhaar.aadhaar_number_encrypted) and _blank(aadhaar.aadhaar_number_masked):
            missing.append('Aadhaar Number')
        if _blank(aadhaar.name_as_per_aadhaar):
            missing.append('Name As per Aadhaar')

    # Bank details: every field of the (single) primary account.
    bank = student.bank_accounts.first()
    if bank is None:
        missing.append('Bank Account (holder name, bank, branch, IFSC, account no.)')
    else:
        for field_name, label in (
            ('account_holder_name', 'Bank Account Holder Name'),
            ('bank_name', 'Bank Name'),
            ('branch_name', 'Branch Name'),
            ('ifsc_code', 'IFSC Code'),
            ('account_number_encrypted', 'Account No'),
        ):
            if _blank(getattr(bank, field_name, None)):
                missing.append(label)

    # Board records: SSC block plus exactly one senior block (HSC or Diploma).
    ssc = student.board_records.filter(level='SSC').first()
    if ssc is None:
        missing.extend([
            'SSC Board Name', 'SSC School Name', 'SSC Passing Year',
            'SSC Seat / Roll Number', 'SSC Total Marks', 'SSC Percentage / CGPA',
        ])
    else:
        for field_name, label in (
            ('board', 'SSC Board Name'),
            ('school_college', 'SSC School Name'),
            ('passing_year', 'SSC Passing Year'),
            ('seat_no', 'SSC Seat / Roll Number'),
            ('marks_obtained', 'SSC Total Marks'),
            ('percentage', 'SSC Percentage / CGPA'),
        ):
            if _blank(getattr(ssc, field_name, None)):
                missing.append(label)
    hsc = student.board_records.filter(level__in=('HSC', 'DIPLOMA')).first()
    if hsc is None:
        missing.extend([
            'HSC / Diploma Stream', 'HSC / Diploma Board', 'HSC / Diploma College',
            'HSC / Diploma Passing Year', 'HSC / Diploma Seat No.',
            'HSC / Diploma Marks', 'HSC / Diploma Percentage',
        ])
    else:
        for field_name, label in (
            ('stream', 'HSC / Diploma Stream'),
            ('board', 'HSC / Diploma Board'),
            ('school_college', 'HSC / Diploma College'),
            ('passing_year', 'HSC / Diploma Passing Year'),
            ('seat_no', 'HSC / Diploma Seat No.'),
            ('marks_obtained', 'HSC / Diploma Marks'),
            ('percentage', 'HSC / Diploma Percentage'),
        ):
            if _blank(getattr(hsc, field_name, None)):
                missing.append(label)

    # Documents: every required upload must have at least one version on file.
    uploaded = set(student.documents.values_list('document_type', flat=True))
    for doc_type, label in (
        ('PHOTO', 'Photo (document)'),
        ('SIGNATURE', 'Signature (document)'),
        ('AADHAAR', 'Aadhaar Card (document)'),
        ('ALLOTMENT_LETTER', 'Institute Allotment Letter (document)'),
        ('SSC_MARKSHEET', 'SSC Marksheet (document)'),
    ):
        if doc_type not in uploaded:
            missing.append(label)
    if 'HSC_MARKSHEET' not in uploaded and 'DIPLOMA_MARKSHEET' not in uploaded:
        missing.append('HSC / Diploma Marksheet (document)')

    return missing


class StudentViewSet(viewsets.ReadOnlyModelViewSet):
    """
    Student viewset supporting directory search, profile retrieval,
    self-service /me/ endpoint, and audited sensitive data reveal.
    """

    permission_classes = [permissions.IsAuthenticated, HasScopeAccess]
    serializer_class = StudentProfileSerializer
    pagination_class = StudentDirectoryPagination
    # Read-only routes stay read-only, but custom actions need POST (document
    # upload), DELETE (document reset) and PATCH (self-service profile
    # update). Without this, ReadOnlyModelViewSet returns 405.
    http_method_names = ['get', 'post', 'put', 'patch', 'delete', 'head', 'options', 'trace']

    def get_serializer_class(self):
        if self.action == 'list':
            return StudentListSerializer
        return StudentProfileSerializer

    def get_permissions(self):
        # Document actions enforce their own scoped checks internally
        # (_can_view_student_docs / _can_delete_doc / owner checks). Relying on
        # HasScopeAccess here would 403 staff POST/DELETE because it only
        # grants SAFE_METHODS to HOD/ACCOUNTANT/FACULTY on student objects.
        document_actions = {
            'list_own_documents', 'upload_own_document', 'download_own_document',
            'delete_own_document', 'list_student_documents', 'upload_student_document',
            'download_student_document', 'delete_student_document',
        }
        if getattr(self, 'action', None) in document_actions:
            return [permissions.IsAuthenticated()]
        return super().get_permissions()

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())

        # Placement suggestion context, computed once per request.
        placement = self._placement_context()

        page = self.paginate_queryset(queryset)
        if page is not None:
            page_student_ids = [s.id for s in page]
            current_enrollments = {
                e.student_id: e
                for e in StudentEnrollment.objects.filter(
                    student_id__in=page_student_ids, is_current=True
                ).select_related('department', 'semester', 'division', 'lab_batch')
            }
            for s in page:
                s._current_enrollment = current_enrollments.get(s.id)

            serializer = self.get_serializer(
                page, many=True, context={**self.get_serializer_context(), 'placement': placement})
            return self.get_paginated_response(serializer.data)

        student_ids = [s.id for s in queryset]
        current_enrollments = {
            e.student_id: e
            for e in StudentEnrollment.objects.filter(
                student_id__in=student_ids, is_current=True
            ).select_related('department', 'semester', 'division', 'lab_batch')
        }
        for s in queryset:
            s._current_enrollment = current_enrollments.get(s.id)

        serializer = self.get_serializer(
            queryset, many=True, context={**self.get_serializer_context(), 'placement': placement})
        return Response(serializer.data)

    def _placement_context(self):
        """Current year start + term for the admission formula suggestion."""
        from apps.academic_structure.models import AcademicContext, AcademicYear
        year = AcademicYear.objects.filter(is_current=True).first()
        ctx = AcademicContext.objects.filter(is_active=True).first()
        try:
            start = int(str(year.code).split('-')[0]) if year else None
        except (ValueError, IndexError):
            start = None
        return {
            'current_year_start': start,
            'current_year_id': str(year.id) if year else None,
            'term': ctx.term if ctx else 'ODD',
        }

    def get_queryset(self):
        user = self.request.user
        if not user or not user.is_authenticated:
            return Student.objects.none()

        qs = Student.objects.select_related('admission_year', 'user').prefetch_related(
            'personal_details',
            'guardians',
            'addresses',
            'aadhaar_details',
            'bank_accounts',
            'documents',
            'eligibility_records',
            'enrollments__department',
            'enrollments__semester',
            'enrollments__division',
            'enrollments__academic_year',
            'enrollments__program',  # F-S4-003: eliminates ~50 extra queries per page
        ).filter(is_active=True)


        scopes = get_user_scopes(user)

        # 1. Sysadmin: system-wide
        if scopes['is_system_wide']:
            return self._apply_filters(qs)

        # 2. Admin Head / Accountant: college-wide
        if scopes['is_college_wide'] or 'ACCOUNTANT' in scopes['roles']:
            return self._apply_filters(qs)

        # 3. HOD / Class Teacher / Faculty: college-wide student directory (all faculty can browse all students)
        if any(r in scopes['roles'] for r in ('HOD', 'CLASS_TEACHER', 'FACULTY')):
            return self._apply_filters(qs)

        # 6. Student: own record only (strict isolation)
        if 'STUDENT' in scopes['roles']:
            return qs.filter(user_id=user.id)

        return Student.objects.none()

    def _apply_filters(self, qs):
        dept = self.request.query_params.get('department_id') or self.request.query_params.get('department')
        sem = self.request.query_params.get('semester_number') or self.request.query_params.get('semester')
        div = self.request.query_params.get('division_id') or self.request.query_params.get('division')
        search = self.request.query_params.get('search')
        gender = self.request.query_params.get('gender')
        status_param = self.request.query_params.get('status')
        has_login = self.request.query_params.get('has_login')

        academic_year = self.request.query_params.get('academic_year_id')
        if academic_year:
            from rest_framework import serializers
            year_id = serializers.UUIDField().run_validation(academic_year)
            qs = qs.filter(enrollments__is_current=True, enrollments__academic_year_id=year_id)
        if dept:
            try:
                uuid.UUID(str(dept))
                qs = qs.filter(enrollments__department_id=dept, enrollments__is_current=True)
            except ValueError:
                code_str = str(dept).upper().replace('-', '_')
                if code_str in ('AIDS', 'AI_DS'):
                    qs = qs.filter(
                        models.Q(enrollments__department__code__iexact='AI_DS') |
                        models.Q(enrollments__department__code__iexact='AIDS'),
                        enrollments__is_current=True,
                    )
                elif code_str in ('ME', 'MAE'):
                    qs = qs.filter(
                        models.Q(enrollments__department__code__iexact='MAE') |
                        models.Q(enrollments__department__code__iexact='ME'),
                        enrollments__is_current=True,
                    )
                else:
                    qs = qs.filter(enrollments__department__code__iexact=dept, enrollments__is_current=True)
        if sem:
            qs = qs.filter(enrollments__semester__number=sem, enrollments__is_current=True)
        if div:
            try:
                uuid.UUID(str(div))
                qs = qs.filter(enrollments__division_id=div, enrollments__is_current=True)
            except ValueError:
                qs = qs.filter(enrollments__division__name__iexact=div, enrollments__is_current=True)
        if gender:
            qs = qs.filter(personal_details__gender__iexact=gender)
        if status_param:
            qs = qs.filter(status__iexact=status_param)
        if has_login is not None and has_login != '':
            if str(has_login).lower() in ('true', '1', 'yes'):
                qs = qs.filter(user__isnull=False)
            elif str(has_login).lower() in ('false', '0', 'no'):
                qs = qs.filter(user__isnull=True)
        year_level = self.request.query_params.get('year_level') or self.request.query_params.get('class_year') or self.request.query_params.get('year')
        if year_level:
            yl_str = str(year_level).strip().upper()
            if yl_str in ('1', 'FY', 'FIRST_YEAR', 'FIRST YEAR'):
                qs = qs.filter(enrollments__semester__year_level=1, enrollments__is_current=True)
            elif yl_str in ('2', 'SY', 'SECOND_YEAR', 'SECOND YEAR'):
                qs = qs.filter(enrollments__semester__year_level=2, enrollments__is_current=True)
            elif yl_str in ('3', 'TY', 'THIRD_YEAR', 'THIRD YEAR'):
                qs = qs.filter(enrollments__semester__year_level=3, enrollments__is_current=True)
            elif yl_str in ('4', 'FINAL', 'FINAL_YEAR', 'FINAL YEAR', 'BTECH', 'B_TECH'):
                qs = qs.filter(enrollments__semester__year_level=4, enrollments__is_current=True)
            elif yl_str.isdigit():
                qs = qs.filter(enrollments__semester__year_level=int(yl_str), enrollments__is_current=True)

        is_dsy = self.request.query_params.get('is_direct_second_year') or self.request.query_params.get('is_dsy')
        if is_dsy is not None and is_dsy != '':
            if str(is_dsy).lower() in ('true', '1', 'yes'):
                qs = qs.filter(is_direct_second_year=True)
            elif str(is_dsy).lower() in ('false', '0', 'no'):
                qs = qs.filter(is_direct_second_year=False)

        eligible_only = self.request.query_params.get('eligible_only') or self.request.query_params.get('is_eligible')
        if eligible_only and str(eligible_only).lower() in ('true', '1', 'yes'):
            # Common rule (all years incl. FY): HOD-endorsed rows plus
            # freshers (FY Sem 1 / DSE Sem 3 admitted in the current year)
            # ONLY when seated in an HOD-created division WITH an assigned
            # class teacher. Import lands students in Div A but teacher-less,
            # so nobody reaches the fee/verification lists until the HOD
            # confirms the class and assigns its teacher.
            from apps.academic_structure.models import AcademicYear
            from django.db.models import Exists, OuterRef, Q
            current_year = AcademicYear.objects.filter(is_current=True).first()
            _cur = StudentEnrollment.objects.filter(student_id=OuterRef('pk'), is_current=True)
            _fresh = models.Q()
            if current_year is not None:
                _fresh = (
                    models.Q(admission_year=current_year, admission_type='FY',
                             _fy_fresh=True)
                    | models.Q(admission_year=current_year, admission_type='DSE',
                               _dse_fresh=True)
                )
            _in_class = dict(division__isnull=False, division__class_teacher__isnull=False)
            qs = qs.annotate(
                _fy_fresh=Exists(_cur.filter(semester__number=1, **_in_class)),
                _dse_fresh=Exists(_cur.filter(semester__number=3, **_in_class)),
            ).filter(
                models.Q(eligibility_records__final_eligible=True) | _fresh
            ).distinct()
        if search:
            search = search.strip()
            qs = qs.filter(
                models.Q(display_name__icontains=search)
                | models.Q(first_name__icontains=search)
                | models.Q(last_name__icontains=search)
                | models.Q(enrollment_no__icontains=search)
                | models.Q(application_id__icontains=search)
                | models.Q(user__username__icontains=search)
            )
        return qs.distinct()

    @action(detail=False, methods=['get'], url_path='me')
    def me(self, request):
        """Retrieve the authenticated student's own full profile."""
        try:
            student = Student.objects.get(user_id=request.user.id, is_active=True)
        except Student.DoesNotExist:
            return Response(
                {'detail': 'Student profile not associated with this account.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        serializer = StudentProfileSerializer(student)
        return Response(serializer.data, status=status.HTTP_200_OK)

    @action(detail=False, methods=['patch'], url_path='me/update')
    def update_me(self, request):
        """
        Student self-service profile update.

        Only the authenticated student may update their OWN record.
        Locked (rejected, never written):
          enrollment_no, application_id, status, admission data,
          enrollments, gender, caste, documents verification flags.
        Editable: full name, personal contact/demographic details,
        guardians, scholarship, permanent address, primary bank account,
        Aadhaar number + name on Aadhaar, SSC/HSC/Diploma board records.
        All changes audited. Address/bank/board writes are atomic:
        any validation failure rolls back the whole save.
        Once profile_locked is True, all self-service writes are rejected
        with 403 — the student gets exactly one editing lifetime ending
        in an explicit lock. Staff unlock is a separate audited action.
        """
        import re

        from django.core.exceptions import ValidationError as DjangoValidationError
        from django.core.validators import validate_email
        from django.db import transaction
        from rest_framework.exceptions import PermissionDenied, ValidationError

        from apps.students.models import StudentGuardian, StudentPersonalDetail

        if not user_has_role(request.user, 'STUDENT'):
            raise PermissionDenied('Only students may update their own profile.')
        try:
            student = Student.objects.get(user_id=request.user.id, is_active=True)
        except Student.DoesNotExist:
            return Response(
                {'detail': 'Student profile not associated with this account.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        if student.profile_locked:
            raise PermissionDenied('Profile is locked permanently. Contact Admin Head for corrections.')

        data = request.data or {}
        changed = []

        def clean_mobile(value, field_name):
            value = str(value or '').strip().replace(' ', '')
            if value and not re.fullmatch(r'\+?\d{10,15}', value):
                raise ValidationError({field_name: 'Enter a valid 10-15 digit mobile number.'})
            return value

        with transaction.atomic():
            # 0. Full name (editable). Split into first/middle/last + display.
            # first_name / last_name keys remain ignored; only full_name writes.
            if 'full_name' in data and data.get('full_name') not in (None, ''):
                full = str(data.get('full_name') or '').strip()
                if not full:
                    raise ValidationError({'full_name': 'Full name cannot be empty.'})
                if len(full) < 3 or len(full) > 150:
                    raise ValidationError({'full_name': 'Full name must be 3-150 characters.'})
                # Unicode-aware: letters from any script plus spaces/dots/
                # hyphens/apostrophes. Digits and symbols stay rejected.
                _name_core = re.sub(r"[\s.'\-]", '', full)
                if not _name_core or not _name_core.isalpha():
                    raise ValidationError({'full_name': 'Full name may only contain letters, spaces, dots, hyphens.'})
                parts = full.split()
                if len(parts) < 2:
                    raise ValidationError({'full_name': 'Enter first and last name.'})
                first = parts[0]
                last = parts[-1]
                middle = ' '.join(parts[1:-1]) if len(parts) > 2 else ''
                if (student.first_name != first or student.middle_name != middle
                        or student.last_name != last or student.display_name != full):
                    student.first_name = first
                    student.middle_name = middle
                    student.last_name = last
                    student.display_name = full
                    student.save(update_fields=['first_name', 'middle_name', 'last_name', 'display_name', 'updated_at'])
                    changed.append('full_name')

            # 1. Personal details (create row if missing)
            # LOCKED: gender and caste come from the admission record and can
            # never be changed here — not even once. Corrections go through
            # Admin Head.
            personal_data = data.get('personal') or {}
            if isinstance(personal_data, dict) and personal_data:
                if 'gender' in personal_data:
                    raise ValidationError(
                        {'personal.gender': 'Gender is locked from your admission record. Contact Admin Head for corrections.'}
                    )
                if 'caste' in personal_data:
                    raise ValidationError(
                        {'personal.caste': 'Sub-caste is locked from your admission record. Contact Admin Head for corrections.'}
                    )
                allowed = {
                    'date_of_birth', 'place_of_birth', 'religion',
                    'nationality', 'mother_tongue', 'domicile_state',
                    'student_email', 'student_mobile', 'blood_group',
                    'marital_status', 'abc_id',
                }
                personal, _ = StudentPersonalDetail.objects.get_or_create(student=student)
                for field_name, value in personal_data.items():
                    if field_name not in allowed:
                        continue
                    if field_name == 'date_of_birth' and value:
                        try:
                            dob = value if hasattr(value, 'year') else __import__('datetime').date.fromisoformat(str(value))
                        except ValueError:
                            raise ValidationError({'personal.date_of_birth': 'Use YYYY-MM-DD format.'})
                        if dob > __import__('datetime').date.today():
                            raise ValidationError({'personal.date_of_birth': 'Date of birth cannot be in the future.'})
                        value = dob
                    elif field_name == 'student_mobile':
                        value = clean_mobile(value, 'personal.student_mobile')
                    elif field_name == 'student_email' and value:
                        try:
                            validate_email(str(value).strip())
                        except DjangoValidationError:
                            raise ValidationError({'personal.student_email': 'Enter a valid email address.'})
                        value = str(value).strip()
                    elif field_name == 'blood_group':
                        # Canonicalize import/historical variants ('B_POS',
                        # 'A NEGATIVE', 'O+ve') to the stored code ('B+',
                        # 'A-', 'O+'); reject anything unmappable so garbage
                        # never lands in a NOT NULL reportable column.
                        canonical = _canonical_blood_group(value)
                        if canonical is None:
                            raise ValidationError(
                                {'personal.blood_group': 'Invalid blood group. Use A+, A-, B+, B-, O+, O- or AB+, AB-.'}
                            )
                        value = canonical
                    elif isinstance(value, str):
                        value = value.strip()
                    if getattr(personal, field_name) != value:
                        setattr(personal, field_name, value)
                        changed.append(f'personal.{field_name}')
                personal.save()
                # Keep login record in sync so sidebar /auth/me/ shows the same email.
                if 'personal.student_email' in changed:
                    new_email = (personal.student_email or '').strip() or None
                    if (request.user.email or None) != new_email:
                        request.user.email = new_email
                        request.user.save(update_fields=['email', 'updated_at'])

            # 2. Guardians (match by relationship, create if missing)
            guardians_data = data.get('guardians') or []
            if isinstance(guardians_data, list):
                for entry in guardians_data:
                    if not isinstance(entry, dict):
                        continue
                    rel = str(entry.get('relationship') or '').strip().upper()
                    if rel not in ('FATHER', 'MOTHER', 'GUARDIAN'):
                        continue
                    guardian, _ = student.guardians.get_or_create(
                        relationship=rel, defaults={'name': ''}
                    )
                    for field_name in ('name', 'mobile', 'email', 'occupation', 'annual_income'):
                        if field_name not in entry:
                            continue
                        value = entry[field_name]
                        if field_name == 'mobile':
                            value = clean_mobile(value, f'guardians.{rel}.mobile')
                        elif field_name == 'annual_income':
                            if value in (None, ''):
                                value = None
                            else:
                                try:
                                    value = int(str(value).replace(',', '').replace('₹', '').strip())
                                except (TypeError, ValueError):
                                    raise ValidationError({f'guardians.{rel}.annual_income': 'Enter annual income as a number.'})
                                if value < 0:
                                    raise ValidationError({f'guardians.{rel}.annual_income': 'Annual income cannot be negative.'})
                        elif field_name == 'email' and value:
                            try:
                                validate_email(str(value).strip())
                            except DjangoValidationError:
                                raise ValidationError({f'guardians.{rel}.email': 'Enter a valid email address.'})
                            value = str(value).strip()
                        elif isinstance(value, str):
                            value = value.strip()
                            if field_name == 'name' and not value:
                                raise ValidationError({f'guardians.{rel}.name': 'Name cannot be empty.'})
                        if getattr(guardian, field_name) != value:
                            setattr(guardian, field_name, value)
                            changed.append(f'guardians.{rel}.{field_name}')
                    guardian.save()

            # 2b. Scholarship (student-level; server enforces No -> NONE).
            if 'scholarship_applied' in data or 'scholarship_type' in data:
                from apps.students.models import Student as _Student
                valid_types = {c for c, _ in _Student.ScholarshipType.choices}
                # Accept frontend labels/codes; normalize to code.
                label_map = {
                    'NONE': 'NONE',
                    'DTE_MINORITY': 'DTE_MINORITY',
                    'DTE_EBC_RCS': 'DTE_EBC_RCS',
                    'OBC_VJNT_SBC_MAINT': 'OBC_VJNT_SBC_MAINT',
                    'OBC_GIRLS_TF_EF': 'OBC_GIRLS_TF_EF',
                    'OBC_PMS': 'OBC_PMS',
                    'SBC_PMS': 'SBC_PMS',
                    'OBC_GIRLS_PMS': 'OBC_GIRLS_PMS',
                    'VJNT_PMS': 'VJNT_PMS',
                    'OBC_TF_EF': 'OBC_TF_EF',
                    'SBC_TF_EF': 'SBC_TF_EF',
                    'VJNT_TF_EF': 'VJNT_TF_EF',
                    'PWD_PMS': 'PWD_PMS',
                    'SC_GOI_PMS': 'SC_GOI_PMS',
                    'SC_MAINT': 'SC_MAINT',
                    'SC_FREESHIP': 'SC_FREESHIP',
                    'ST_GOI_PMS': 'ST_GOI_PMS',
                    'ST_FREESHIP': 'ST_FREESHIP',
                    'NSP_TOPCLASS_PWD': 'NSP_TOPCLASS_PWD',
                    'NSP_PRAGATI': 'NSP_PRAGATI',
                    'NSP_SAKSHAM': 'NSP_SAKSHAM',
                    'NSP_SWANATH': 'NSP_SWANATH',
                }
                raw_applied = data.get('scholarship_applied', student.scholarship_applied)
                if isinstance(raw_applied, str):
                    applied = raw_applied.strip().lower() in ('true', '1', 'yes', 'y')
                else:
                    applied = bool(raw_applied)
                raw_type = data.get('scholarship_type', student.scholarship_type)
                norm_type = label_map.get(str(raw_type or '').strip().upper(), None)
                if norm_type is None:
                    raise ValidationError({'scholarship_type': 'Select a valid scholarship type.'})
                if not applied:
                    norm_type = _Student.ScholarshipType.NONE
                elif norm_type == _Student.ScholarshipType.NONE:
                    raise ValidationError(
                        {'scholarship_type': 'Select a scholarship type when Scholarship Applied is Yes.'}
                    )
                if student.scholarship_applied != applied:
                    student.scholarship_applied = applied
                    changed.append('scholarship_applied')
                if student.scholarship_type != norm_type:
                    student.scholarship_type = norm_type
                    changed.append('scholarship_type')
                student.save(update_fields=['scholarship_applied', 'scholarship_type', 'updated_at'])

            # 3. Permanent address (create if missing)
            address_data = data.get('address') or {}
            if isinstance(address_data, dict) and address_data:
                allowed = {
                    'address_line_1', 'address_line_2', 'address_line_3',
                    'village', 'taluka', 'district', 'state', 'pincode',
                }
                address, _ = student.addresses.get_or_create(
                    address_type=StudentAddress.AddressType.PERMANENT,
                    defaults={'address_line_1': '', 'state': ''},
                )
                for field_name, value in address_data.items():
                    if field_name not in allowed:
                        continue
                    value = str(value or '').strip()
                    if field_name == 'address_line_1' and not value:
                        raise ValidationError({'address.address_line_1': 'Address cannot be empty.'})
                    if field_name == 'pincode' and value and not re.fullmatch(r'\d{6}', value):
                        raise ValidationError({'address.pincode': 'Pincode must be 6 digits.'})
                    if getattr(address, field_name) != value:
                        setattr(address, field_name, value)
                        changed.append(f'address.{field_name}')
                address.save()

            # 4. Primary bank account (create if missing; number re-masked)
            bank_data = data.get('bank') or {}
            if isinstance(bank_data, dict) and bank_data:
                allowed = {
                    'account_holder_name', 'bank_name', 'branch_name',
                    'ifsc_code', 'account_number',
                }
                bank = student.bank_accounts.filter(is_primary=True).first()
                if bank is None:
                    if not bank_data.get('account_number'):
                        raise ValidationError({'bank.account_number': 'Account number is required.'})
                    bank = StudentBankAccount(
                        student=student,
                        account_holder_name='',
                        bank_name='',
                        ifsc_code='',
                        account_number_encrypted='',
                        account_number_masked='',
                        is_primary=True,
                    )
                for field_name, value in bank_data.items():
                    if field_name not in allowed:
                        continue
                    value = str(value or '').strip()
                    if field_name == 'account_number' and value:
                        digits = re.sub(r'\D', '', value)
                        if not 9 <= len(digits) <= 18:
                            raise ValidationError({'bank.account_number': 'Account number must be 9-18 digits.'})
                        require_encryption_for_write()
                        bank.account_number_encrypted = encrypt_value(digits)
                        bank.account_number_masked = f'XXXXXXXX{digits[-4:]}'
                        changed.append('bank.account_number')
                    elif field_name == 'ifsc_code' and value:
                        value = value.upper()
                        if not re.fullmatch(r'[A-Z]{4}0[A-Z0-9]{6}', value):
                            raise ValidationError({'bank.ifsc_code': 'IFSC must look like SBIN0001234.'})
                        if bank.ifsc_code != value:
                            bank.ifsc_code = value
                            changed.append('bank.ifsc_code')
                    elif field_name in ('account_holder_name', 'bank_name', 'branch_name'):
                        if field_name in ('account_holder_name', 'bank_name') and not value:
                            raise ValidationError({f'bank.{field_name}': 'This field cannot be empty.'})
                        if getattr(bank, field_name) != value:
                            setattr(bank, field_name, value)
                            changed.append(f'bank.{field_name}')
                bank.save()

            # 5. Aadhaar (editable). Number re-encrypted + masked, verified
            # reset on change since staff must re-verify the new number.
            aadhaar_data = data.get('aadhaar') or {}
            if isinstance(aadhaar_data, dict) and aadhaar_data:
                from apps.students.models import StudentAadhaarDetail
                try:
                    aadhaar = student.aadhaar_details
                except StudentAadhaarDetail.DoesNotExist:
                    aadhaar = StudentAadhaarDetail(
                        student=student,
                        aadhaar_number_encrypted='',
                        aadhaar_number_masked='',
                    )
                if 'name_as_per_aadhaar' in aadhaar_data:
                    new_name = str(aadhaar_data.get('name_as_per_aadhaar') or '').strip()
                    if new_name and (len(new_name) < 3 or len(new_name) > 150):
                        raise ValidationError({'aadhaar.name_as_per_aadhaar': 'Name on Aadhaar must be 3-150 characters.'})
                    if (aadhaar.name_as_per_aadhaar or '') != new_name:
                        aadhaar.name_as_per_aadhaar = new_name
                        changed.append('aadhaar.name_as_per_aadhaar')
                if 'aadhaar_number' in aadhaar_data and str(aadhaar_data.get('aadhaar_number') or '').strip():
                    raw = re.sub(r'\D', '', str(aadhaar_data.get('aadhaar_number')))
                    if not re.fullmatch(r'[2-9]\d{11}', raw):
                        raise ValidationError({'aadhaar.aadhaar_number': 'Aadhaar must be 12 digits starting 2-9.'})
                    require_encryption_for_write()
                    masked = f'XXXX-XXXX-{raw[-4:]}'
                    if (aadhaar.aadhaar_number_masked or '') != masked:
                        aadhaar.aadhaar_number_encrypted = encrypt_value(raw)
                        aadhaar.aadhaar_number_masked = masked
                        aadhaar.verified = False
                        changed.append('aadhaar.aadhaar_number')
                aadhaar.save()

            # 6. Board records — SSC / HSC / DIPLOMA qualifying details.
            # Accepts {ssc: {...}, hsc: {...}} with keys:
            # stream, board, school_college, passing_year, seat_no,
            # marks_obtained, percentage.
            for key, default_level in (('ssc', 'SSC'), ('hsc', None)):
                entry = data.get(key) or {}
                if not isinstance(entry, dict) or not entry:
                    continue
                from apps.students.models import StudentBoardRecord
                level = str(entry.get('level') or default_level or '').strip().upper()
                if key == 'hsc' and level not in ('HSC', 'DIPLOMA'):
                    level = 'DIPLOMA' if student.is_direct_second_year else 'HSC'
                if level not in ('SSC', 'HSC', 'DIPLOMA'):
                    raise ValidationError({f'{key}.level': 'Level must be SSC, HSC or DIPLOMA.'})
                allowed = {
                    'stream', 'board', 'school_college', 'passing_year',
                    'seat_no', 'marks_obtained', 'percentage',
                }
                cleaned = {}
                for field_name in allowed:
                    if field_name not in entry:
                        continue
                    value = str(entry[field_name] or '').strip()
                    if len(value) > 255:
                        raise ValidationError({f'{key}.{field_name}': 'Too long (max 255).'})
                    if '<' in value or '>' in value:
                        raise ValidationError({f'{key}.{field_name}': 'Angle brackets are not allowed.'})
                    cleaned[field_name] = value
                if not cleaned:
                    continue
                if 'passing_year' in cleaned and cleaned['passing_year']:
                    if not re.fullmatch(r'(19|20)\d{2}', cleaned['passing_year']):
                        raise ValidationError({f'{key}.passing_year': 'Passing year must be YYYY, e.g. 2022.'})
                record, _ = student.board_records.get_or_create(
                    level=level,
                    defaults={'stream': '', 'board': '', 'school_college': ''},
                )
                for field_name, value in cleaned.items():
                    if getattr(record, field_name) != value:
                        setattr(record, field_name, value)
                        changed.append(f'{key}.{field_name}')
                record.save()

        if changed:
            audit_log(
                request=request,
                actor=request.user,
                action=AuditLog.Action.UPDATE,
                target_type='Student',
                target_id=str(student.id),
                target_display=student.display_name,
                reason='Student self-service profile update',
                description=f"Student updated own profile: {', '.join(sorted(set(changed)))}.",
            )

        serializer = StudentProfileSerializer(student)
        return Response(
            {'detail': 'Profile updated successfully.', 'changed': sorted(set(changed)), 'profile': serializer.data},
            status=status.HTTP_200_OK,
        )

    @action(detail=False, methods=['post'], url_path='me/lock')
    def lock_me(self, request):
        """
        One-time permanent self-lock.

        Blocked unless the profile is COMPLETE: every field the student is
        responsible for is filled (personal details incl. blood group,
        guardians, address, Aadhaar, bank, SSC + HSC/Diploma records) and
        every required document is uploaded (photo, signature, Aadhaar card,
        allotment letter, SSC marksheet, HSC/Diploma marksheet). Server-side
        gate — the frontend check alone is advisory and is mirrored here so
        an API caller cannot shortcut it. Identity/admission fields locked
        server-side are excluded: never the student's responsibility.

        The student confirms they are done editing. After this call the
        profile can never be edited or self-uploaded again by the student
        (update_me + own document upload/delete return 403). Staff unlock
        via unlock (SYSADMIN/ADMIN_HEAD) is the only recourse, audited.
        Idempotent-safe: locking twice returns 400, never re-opens.
        """
        from django.db import transaction
        from django.utils import timezone as _tz
        from rest_framework.exceptions import PermissionDenied

        if not user_has_role(request.user, 'STUDENT'):
            raise PermissionDenied('Only students may lock their own profile.')
        try:
            student = Student.objects.get(user_id=request.user.id, is_active=True)
        except Student.DoesNotExist:
            return Response(
                {'detail': 'Student profile not associated with this account.'},
                status=status.HTTP_404_NOT_FOUND,
            )
        if student.profile_locked:
            return Response(
                {'detail': 'Profile is already locked permanently.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        missing = _profile_lock_missing(student)
        if missing:
            return Response(
                {
                    'detail': (
                        'Profile is incomplete. Fill every field and upload every '
                        'document before locking.'
                    ),
                    'missing': missing,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )
        with transaction.atomic():
            student = Student.objects.select_for_update().get(id=student.id)
            if student.profile_locked:
                return Response(
                    {'detail': 'Profile is already locked permanently.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            student.profile_locked = True
            student.profile_locked_at = _tz.now()
            student.save(update_fields=['profile_locked', 'profile_locked_at', 'updated_at'])
            audit_log(
                request=request,
                actor=request.user,
                action=AuditLog.Action.UPDATE,
                target_type='Student',
                target_id=str(student.id),
                target_display=student.display_name,
                reason='Student one-time profile lock',
                description='Student permanently locked their own profile after self-service edit.',
            )
        serializer = StudentProfileSerializer(student)
        return Response(
            {'detail': 'Profile locked permanently. No further edits are allowed.', 'profile': serializer.data},
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=['post'], url_path='unlock')
    def unlock(self, request, pk=None):
        """
        Staff unlock for a locked student profile (recourse path).

        Requires SYSADMIN or ADMIN_HEAD (or superuser), or the HOD of the
        student's current-enrollment department. Reason (min 5 chars)
        is mandatory and audited. Students can never call this for
        themselves — it is detail-route + role-gated.
        Note: earlier teacher reviews / HOD endorsements stay on record;
        unlocking only re-opens self-service editing for corrections.
        """
        from django.db import transaction
        from rest_framework.exceptions import PermissionDenied, ValidationError

        student = self.get_object()
        user = request.user
        scopes = get_user_scopes(user)
        current_enrollment = student.enrollments.filter(is_current=True).first()
        # Authorization mirrors assign_division: sysadmin/admin head act
        # college-wide; a HOD may act only on students whose current
        # enrollment belongs to one of their scoped departments.
        is_privileged_staff = (
            user.is_superuser
            or user_has_role(user, 'SYSADMIN')
            or user_has_role(user, 'ADMIN_HEAD')
            or user_has_permission(user, 'student.account_manage')
        )
        is_dept_hod = (
            'HOD' in scopes['roles']
            and current_enrollment is not None
            and current_enrollment.department_id in scopes['department_ids']
        )
        if not (is_privileged_staff or is_dept_hod):
            raise PermissionDenied('Only the department HOD or an Administrator can unlock a student profile.')
        reason = str(request.data.get('reason') or '').strip()
        if len(reason) < 5:
            raise ValidationError({'reason': 'A reason of at least 5 characters is required.'})
        with transaction.atomic():
            student = Student.objects.select_for_update().get(id=student.id)
            if not student.profile_locked:
                return Response(
                    {'detail': 'Profile is not locked.'},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            student.profile_locked = False
            student.profile_locked_at = None
            student.save(update_fields=['profile_locked', 'profile_locked_at', 'updated_at'])
            audit_log(
                request=request,
                actor=user,
                action=AuditLog.Action.UPDATE,
                target_type='Student',
                target_id=str(student.id),
                target_display=student.display_name,
                reason=reason,
                description=(
                    f"Student profile unlocked by "
                    f"{'HOD (own department)' if is_dept_hod and not is_privileged_staff else 'admin staff'}: {reason}"
                ),
            )
        serializer = StudentProfileSerializer(student)
        return Response(
            {'detail': 'Profile unlocked. Student may edit once more.', 'profile': serializer.data},
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=['post'], url_path='reset-password')
    def reset_password(self, request, pk=None):
        """
        Staff/HOD reset of a student's login password.

        For students who cannot even use change-password because they
        forgot their password (no working forgot-password email/SMS).

        Authorization mirrors `unlock`: SYSADMIN / ADMIN_HEAD unrestricted,
        HOD restricted to students whose current enrollment department is
        one of their scoped departments. Everyone else (including STUDENT
        tokens) is denied before any password work happens.

        The caller types the new password. It is validated against the
        project password rules, must differ from the login username, and
        the student is forced to change it at next login
        (must_change_password=True). The previous hash is recorded in
        PasswordHistory per project convention. The new password is never
        logged, echoed back, or returned.
        """
        from django.contrib.auth import get_user_model
        from django.contrib.auth.password_validation import validate_password
        from django.db import transaction
        from rest_framework.exceptions import PermissionDenied, ValidationError

        from apps.authentication.models import PasswordHistory

        User = get_user_model()
        student = self.get_object()
        user = request.user
        scopes = get_user_scopes(user)

        current_enrollment = student.enrollments.filter(is_current=True).first()
        is_privileged_staff = (
            user.is_superuser
            or 'SYSADMIN' in scopes['roles']
            or 'ADMIN_HEAD' in scopes['roles']
            or user_has_permission(user, 'student.account_manage')
        )
        is_dept_hod = (
            'HOD' in scopes['roles']
            and current_enrollment is not None
            and current_enrollment.department_id in scopes['department_ids']
        )
        if not (is_privileged_staff or is_dept_hod):
            raise PermissionDenied('Only the department HOD or an Administrator can reset a student password.')

        target_user = student.user
        if target_user is None or not target_user.is_active:
            return Response(
                {'detail': 'Student has no active login account to reset.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if 'COLLEGE_ADMIN' in scopes['roles'] and not scopes['is_system_wide'] and (
            target_user.user_type != User.UserType.STUDENT or target_user.is_superuser or target_user.is_staff
            or target_user.role_assignments.filter(status='ACTIVE').exclude(role__codename='STUDENT').exists()
        ):
            raise PermissionDenied('Only student login accounts can be reset here.')

        new_password = str(request.data.get('new_password') or '')
        reason = str(request.data.get('reason') or '').strip()
        if len(reason) < 5:
            raise ValidationError({'reason': 'A reason of at least 5 characters is required.'})
        if new_password == target_user.username:
            raise ValidationError(
                {'new_password': 'New password cannot be the same as the login username.'}
            )
        try:
            validate_password(new_password, user=target_user)
        except Exception as exc:
            raise ValidationError({'new_password': getattr(exc, 'messages', None) or [str(exc)]})

        # Record the hash that was previously active so it cannot be silently
        # reused later (PasswordHistory rows hold the hash set at a change,
        # per ChangePasswordView convention).
        with transaction.atomic():
            target_user = User.objects.select_for_update().get(id=student.user_id)
            previous_hash = target_user.password
            target_user.set_password(new_password)
            target_user.must_change_password = True
            target_user.save(update_fields=['password', 'must_change_password', 'updated_at'])
            PasswordHistory.objects.create(
                user=target_user,
                password_hash=previous_hash,
            )
            # Also record the temporary hash so the student cannot switch
            # back to the HOD-typed password later (see ChangePasswordView).
            PasswordHistory.objects.create(
                user=target_user,
                password_hash=target_user.password,
            )
            audit_log(
                request=request,
                actor=user,
                action=AuditLog.Action.PASSWORD_CHANGE,
                target_type='User',
                target_id=str(target_user.id),
                target_display=target_user.username,
                reason=reason,
                description=(
                    "Student login password reset by "
                    f"{'HOD (own department)' if is_dept_hod and not is_privileged_staff else 'admin staff'}: {reason}"
                ),
            )
        return Response(
            {
                'detail': (
                    'Password reset. Share it with the student directly; the '
                    'student must change it at next login.'
                ),
                'must_change_password': True,
            },
            status=status.HTTP_200_OK,
        )

    @action(detail=True, methods=['post'], url_path='reveal')
    def reveal_sensitive(self, request, pk=None):
        """
        Reveal unmasked sensitive values (Aadhaar, Bank) with mandatory audit logging.
        Requires 'student.sensitive_reveal' permission.
        """
        student = self.get_object()

        # Authorization check
        if not user_has_permission(request.user, 'student.sensitive_reveal') and not request.user.is_superuser:
            return Response(
                {'detail': 'You do not have permission to reveal sensitive student data.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        reason = str(request.data.get('reason', '') or '').strip()
        if len(reason) < 5:
            return Response(
                {'detail': 'A justification reason of at least 5 characters is required.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from apps.audit.services import sensitive_reveal_allowed
        from apps.common.http import no_store
        if not sensitive_reveal_allowed(request.user):
            return Response(
                {'detail': 'Too many reveals in the last hour. Try again later.'},
                status=429,
            )

        # Audit log the reveal event
        audit_log(
            request=request,
            actor=request.user,
            action=AuditLog.Action.SENSITIVE_REVEAL,
            target_type='Student',
            target_id=str(student.id),
            target_display=student.display_name,
            reason=reason,
            description=f"Sensitive data reveal for student '{student.display_name}'.",
        )

        aadhaar = getattr(student, 'aadhaar_details', None)
        bank_account = student.bank_accounts.filter(is_primary=True).first()

        aadhaar_number = (
            decrypt_value(aadhaar.aadhaar_number_encrypted)
            if aadhaar and getattr(aadhaar, 'aadhaar_number_encrypted', '') else None
        )
        bank_account_number = (
            decrypt_value(bank_account.account_number_encrypted)
            if bank_account and getattr(bank_account, 'account_number_encrypted', '') else None
        )

        return no_store(Response({
            'aadhaar_number': aadhaar_number,
            'bank_account_number': bank_account_number,
            'revealed_at': timezone.now(),
            'message': 'Sensitive data unmasked. Access has been logged to the security audit trail.',
        }, status=status.HTTP_200_OK))

    @action(detail=True, methods=['post'], url_path='assign-division')
    def assign_division(self, request, pk=None):
        """
        HOD / Sysadmin / Admin Head assigns or edits a student's division.
        HOD can only edit division for students enrolled in their own department.
        """
        student = self.get_object()
        user = request.user
        scopes = get_user_scopes(user)

        current_enrollment = student.enrollments.filter(is_current=True).first()
        if not current_enrollment:
            return Response(
                {'detail': 'Student has no active enrollment record.'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Permission check: Sysadmin, Admin Head, or HOD of this student's department
        is_sysadmin = scopes['is_system_wide'] or user.is_superuser
        is_admin_head = 'ADMIN_HEAD' in scopes['roles'] or user_has_permission(user, 'academic.class_manage')
        is_dept_hod = (
            'HOD' in scopes['roles']
            and current_enrollment.department_id in scopes['department_ids']
        )

        if not (is_sysadmin or is_admin_head or is_dept_hod):
            return Response(
                {'detail': 'Only the department HOD or an Administrator can assign or edit student divisions.'},
                status=status.HTTP_403_FORBIDDEN,
            )

        division_id = request.data.get('division_id')
        division_obj = None

        if division_id:
            from apps.academic_structure.models import Division
            try:
                division_obj = Division.objects.get(id=division_id)
            except (Division.DoesNotExist, ValueError):
                return Response(
                    {'detail': 'Specified division does not exist.'},
                    status=status.HTTP_404_NOT_FOUND,
                )

            # Ensure division belongs to the student's department
            if division_obj.department_id != current_enrollment.department_id:
                return Response(
                    {'detail': f"Division '{division_obj.name}' belongs to a different department ({division_obj.department.code})."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # Ensure division belongs to the student's CURRENT semester.
            # Seating across semesters corrupts rosters, verification queues
            # and the Results page (semester rows derive from enrollment).
            if division_obj.semester_id != current_enrollment.semester_id:
                return Response(
                    {'detail': (
                        f"Division '{division_obj.name}' is a Semester {division_obj.semester.number} class, "
                        f"but the student is in Semester {current_enrollment.semester.number}. "
                        'Seat the student in a division of their own semester.'
                    )},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        lab_batch_id = request.data.get('lab_batch_id')
        lab_batch_obj = None
        if lab_batch_id:
            from apps.academic_structure.models import LabBatch
            try:
                lab_batch_obj = LabBatch.objects.get(id=lab_batch_id)
            except (LabBatch.DoesNotExist, ValueError):
                return Response(
                    {'detail': 'Specified lab batch does not exist.'},
                    status=status.HTTP_404_NOT_FOUND,
                )

            target_div = division_obj or current_enrollment.division
            if target_div and lab_batch_obj.division_id != target_div.id:
                return Response(
                    {'detail': f"Lab batch '{lab_batch_obj.name}' does not belong to Division '{target_div.name}'."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        old_div_name = current_enrollment.division.name if current_enrollment.division else 'Unassigned'
        old_batch_name = current_enrollment.lab_batch.name if current_enrollment.lab_batch else 'Unassigned'

        update_fields = ['updated_at']
        if division_id is not None or 'division_id' in request.data:
            current_enrollment.division = division_obj
            update_fields.append('division')
        if lab_batch_id is not None or 'lab_batch_id' in request.data:
            current_enrollment.lab_batch = lab_batch_obj
            update_fields.append('lab_batch')
        # HOD touch = placement finalized (formula suggestion accepted/corrected).
        if not current_enrollment.placement_confirmed:
            current_enrollment.placement_confirmed = True
            update_fields.append('placement_confirmed')

        current_enrollment.save(update_fields=update_fields)

        new_div_name = current_enrollment.division.name if current_enrollment.division else 'Unassigned'
        new_batch_name = current_enrollment.lab_batch.name if current_enrollment.lab_batch else 'Unassigned'

        audit_log(
            request=request,
            actor=user,
            action=AuditLog.Action.UPDATE,
            target_type='StudentEnrollment',
            target_id=str(current_enrollment.id),
            target_display=f"{student.display_name} -> Div {new_div_name} / Batch {new_batch_name}",
            reason=request.data.get('reason', 'HOD student division/batch allocation'),
            description=f"Changed division ({old_div_name} -> {new_div_name}) and lab batch ({old_batch_name} -> {new_batch_name}) for {student.display_name}.",
        )

        return Response({
            'detail': f"Student division/batch updated to Div {new_div_name} / Batch {new_batch_name}.",
            'student_id': str(student.id),
            'division_id': str(current_enrollment.division_id) if current_enrollment.division_id else None,
            'division_name': new_div_name,
            'lab_batch_id': str(current_enrollment.lab_batch_id) if current_enrollment.lab_batch_id else None,
            'lab_batch_name': new_batch_name,
        }, status=status.HTTP_200_OK)

    # ─── Student document uploads (photo / signature / allotment / marksheets) ───
    # Production policy:
    # - ALLOTMENT_LETTER max 200 KB, all other images/documents max 150 KB.
    # - Old versions cleaned: only the latest version per type is kept
    #   (previous files + rows deleted on re-upload; audit log keeps history).
    # - AADHAAR is sensitive: HOD / Class Teacher (scoped) + Admin Head /
    #   Sysadmin / owner only. Accountant sees ONLY allotment letters and may
    #   ONLY reset (delete) allotment letters — nothing else.
    # - Strong file check: extension + magic bytes + Pillow image verify +
    #   PDF malicious-primitive scan. No migration: bytes go to default_storage
    #   (local MEDIA_ROOT in dev, S3 when AWS_STORAGE_* env is set), metadata in
    #   StudentDocument.file_path.
    DOCUMENT_SIZE_LIMITS = {
        'ALLOTMENT_LETTER': 200 * 1024,
    }
    DOCUMENT_DEFAULT_MAX_BYTES = 150 * 1024
    DOCUMENT_ALLOWED_EXTS = {
        'PHOTO': {'jpg', 'jpeg', 'png'},
        'SIGNATURE': {'jpg', 'jpeg', 'png'},
        'AADHAAR': {'pdf', 'jpg', 'jpeg', 'png'},
        'ALLOTMENT_LETTER': {'pdf', 'jpg', 'jpeg', 'png'},
        'SSC_MARKSHEET': {'pdf', 'jpg', 'jpeg', 'png'},
        'HSC_MARKSHEET': {'pdf', 'jpg', 'jpeg', 'png'},
        'DIPLOMA_MARKSHEET': {'pdf', 'jpg', 'jpeg', 'png'},
        'CASTE_CERTIFICATE': {'pdf', 'jpg', 'jpeg', 'png'},
        'INCOME_CERTIFICATE': {'pdf', 'jpg', 'jpeg', 'png'},
        'OTHER': {'pdf', 'jpg', 'jpeg', 'png'},
    }
    SENSITIVE_DOC_TYPES = {'AADHAAR'}

    def _doc_limit_for(self, doc_type):
        return self.DOCUMENT_SIZE_LIMITS.get(doc_type, self.DOCUMENT_DEFAULT_MAX_BYTES)

    def _student_scope_ids(self, user):
        try:
            scopes = get_user_scopes(user)
        except Exception:
            return set(), set()
        return (
            {str(x) for x in (scopes.get('department_ids', []) or [])},
            {str(x) for x in (scopes.get('division_ids', []) or [])},
        )

    def _student_dept_div(self, student):
        try:
            curr = student.enrollments.filter(is_current=True).select_related('department', 'division').first()
        except Exception:
            return None, None
        if not curr:
            return None, None
        return (
            str(curr.department_id) if curr.department_id else None,
            str(curr.division_id) if curr.division_id else None,
        )

    def _is_owner(self, user, student):
        return bool(user and user.is_authenticated and getattr(student, 'user_id', None) and student.user_id == user.id)

    def _is_privileged_admin(self, user):
        if getattr(user, 'is_superuser', False):
            return True
        for role in ('SYSADMIN', 'ADMIN_HEAD'):
            try:
                if user_has_role(user, role):
                    return True
            except Exception:
                continue
        return False

    def _can_view_doc(self, user, student, doc_type):
        """Scoped view/download check per document type."""
        if not user or not user.is_authenticated:
            return False
        if self._is_owner(user, student) or self._is_privileged_admin(user):
            return True
        if doc_type in self.SENSITIVE_DOC_TYPES:
            # Aadhaar: HOD of student's department, or class teacher of
            # student's division only. Accountant / general faculty denied.
            dept_id, div_id = self._student_dept_div(student)
            dept_ids, div_ids = self._student_scope_ids(user)
            try:
                if user_has_role(user, 'HOD') and dept_id and dept_id in dept_ids:
                    return True
            except Exception:
                pass
            try:
                if user_has_role(user, 'CLASS_TEACHER') and div_id and div_id in div_ids:
                    return True
            except Exception:
                pass
            return False
        # Standard docs (allotment/photo/marksheets):
        if doc_type == 'ALLOTMENT_LETTER':
            for role in ('HOD', 'CLASS_TEACHER', 'ACCOUNTANT', 'FACULTY'):
                try:
                    if user_has_role(user, role):
                        return True
                except Exception:
                    continue
            return False
        for role in ('HOD', 'CLASS_TEACHER', 'FACULTY'):
            try:
                if user_has_role(user, role):
                    return True
            except Exception:
                continue
        return False

    def _can_view_student_docs(self, user, student):
        # Legacy broad check kept for list endpoints; per-doc filtering
        # happens in the list views (sensitive types hidden without privilege).
        if not user or not user.is_authenticated:
            return False
        if self._is_owner(user, student) or self._is_privileged_admin(user):
            return True
        for role in ('HOD', 'CLASS_TEACHER', 'ACCOUNTANT', 'FACULTY'):
            try:
                if user_has_role(user, role):
                    return True
            except Exception:
                continue
        return False

    def _can_upload_for(self, user, student):
        # Owner (self) + Admin Head / Sysadmin only. Accountant/HOD/CT/Faculty
        # cannot upload on behalf — accountant gets reset (delete) only.
        if self._is_owner(user, student) or self._is_privileged_admin(user):
            return True
        return False

    def _can_delete_doc(self, user, student, doc):
        if self._is_owner(user, student) or self._is_privileged_admin(user):
            return True
        # Accountant: reset ONLY the allotment letter, nothing else.
        try:
            if doc.document_type == 'ALLOTMENT_LETTER' and user_has_role(user, 'ACCOUNTANT'):
                return True
        except Exception:
            pass
        return False

    def _validate_file_content(self, doc_type, content, ext):
        from rest_framework.exceptions import ValidationError
        if not content:
            raise ValidationError({'file': 'Empty file.'})
        # Magic-byte verification (extension alone is spoofable).
        head = bytes(content[:8])
        is_jpg = head[:3] == b'\xff\xd8\xff'
        is_png = head[:8] == b'\x89PNG\r\n\x1a\n'
        is_pdf = content[:5] == b'%PDF-'
        if ext in ('jpg', 'jpeg'):
            if not is_jpg:
                raise ValidationError({'file': 'File content is not a valid JPEG.'})
        elif ext == 'png':
            if not is_png:
                raise ValidationError({'file': 'File content is not a valid PNG.'})
        elif ext == 'pdf':
            if not is_pdf:
                raise ValidationError({'file': 'File content is not a valid PDF.'})
        else:
            raise ValidationError({'file': f"Extension .{ext} not allowed."})
        # Pillow integrity verify for images (catches renamed scripts).
        if ext in ('jpg', 'jpeg', 'png'):
            try:
                from io import BytesIO
                from PIL import Image
                img = Image.open(BytesIO(content))
                img.verify()
            except Exception:
                raise ValidationError({'file': 'Corrupt or fake image file.'})
        # Basic malicious-PDF primitive scan.
        if ext == 'pdf':
            lowered = content.lower()
            for marker in (b'/javascript', b'/js ', b'/launch', b'/embeddedfile', b'/xfa'):
                if marker in lowered:
                    raise ValidationError({'file': 'PDF contains active content and is not allowed.'})

    def _save_student_document(self, student, doc_type, uploaded_file, title=''):
        import hashlib
        import mimetypes
        import os
        import re
        from django.core.files.storage import default_storage

        from apps.students.models import StudentDocument

        valid_types = {c for c, _ in StudentDocument.DocType.choices}
        if doc_type not in valid_types:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'document_type': f"Must be one of {sorted(valid_types)}."})
        if not uploaded_file:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'file': 'No file uploaded.'})

        max_bytes = self._doc_limit_for(doc_type)
        if uploaded_file.size > max_bytes:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({
                'file': f"File too large ({uploaded_file.size // 1024} KB). Max for {doc_type} is {max_bytes // 1024} KB."
            })
        if uploaded_file.size == 0:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'file': 'Empty file.'})

        orig_name = getattr(uploaded_file, 'name', '') or 'upload'
        if len(orig_name) > 120:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'file': 'Filename too long (max 120 chars).'})
        ext = (os.path.splitext(orig_name)[1] or '').lower().lstrip('.')
        allowed = self.DOCUMENT_ALLOWED_EXTS.get(doc_type, {'pdf', 'jpg', 'jpeg', 'png'})
        if ext not in allowed:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'file': f"Extension .{ext or '?'} not allowed for {doc_type}. Allowed: {sorted(allowed)}."})

        # Read bytes once for strong validation + checksum + storage.
        uploaded_file.seek(0)
        content = uploaded_file.read()
        uploaded_file.seek(0)
        if len(content) != uploaded_file.size and len(content) == 0:
            from rest_framework.exceptions import ValidationError
            raise ValidationError({'file': 'Could not read uploaded file.'})
        self._validate_file_content(doc_type, content, ext)

        safe_base = re.sub(r'[^A-Za-z0-9._-]', '_', orig_name)[-80:] or f"upload.{ext}"
        latest = student.documents.filter(document_type=doc_type).order_by('-version').first()
        version = (latest.version + 1) if latest else 1
        rel_path = f"student_documents/{student.id}/{doc_type}_v{version}_{safe_base}"

        checksum = hashlib.sha256(content).hexdigest()
        saved_path = default_storage.save(rel_path, uploaded_file)
        mime = mimetypes.guess_type(saved_path)[0] or getattr(uploaded_file, 'content_type', '') or 'application/octet-stream'

        doc = student.documents.create(
            document_type=doc_type,
            title=(title or f"{doc_type} v{version}")[:200],
            file_path=saved_path,
            file_size=len(content),
            mime_type=mime[:100],
            checksum=checksum,
            version=version,
        )
        # Clean old versions: keep only the latest per type (files + rows).
        try:
            stale = list(student.documents.filter(document_type=doc_type).exclude(id=doc.id))
            for old in stale:
                try:
                    if old.file_path and default_storage.exists(old.file_path):
                        default_storage.delete(old.file_path)
                except Exception:
                    pass
                old.delete()
        except Exception:
            pass
        return doc

    def _get_owned_student(self, request):
        from apps.students.models import Student
        try:
            return Student.objects.get(user_id=request.user.id, is_active=True)
        except Student.DoesNotExist:
            return None

    @action(detail=False, methods=['get'], url_path='me/documents')
    def list_own_documents(self, request):
        from apps.students.serializers import StudentDocumentSerializer
        student = self._get_owned_student(request)
        if student is None:
            return Response({'detail': 'Student profile not associated with this account.'}, status=status.HTTP_404_NOT_FOUND)
        docs = student.documents.all().order_by('document_type', '-version')
        return Response(StudentDocumentSerializer(docs, many=True).data, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='me/documents/upload')
    def upload_own_document(self, request):
        from rest_framework.exceptions import PermissionDenied
        if not user_has_role(request.user, 'STUDENT'):
            raise PermissionDenied('Only students may upload their own documents.')
        student = self._get_owned_student(request)
        if student is None:
            return Response({'detail': 'Student profile not associated with this account.'}, status=status.HTTP_404_NOT_FOUND)
        if student.profile_locked:
            raise PermissionDenied('Profile is locked permanently. Contact Admin Head for corrections.')
        doc_type = str(request.data.get('document_type') or '').strip().upper()
        uploaded_file = request.FILES.get('file')
        title = str(request.data.get('title') or '').strip()
        doc = self._save_student_document(student, doc_type, uploaded_file, title)
        audit_log(
            request=request, actor=request.user, action=AuditLog.Action.UPDATE,
            target_type='StudentDocument', target_id=str(doc.id), target_display=f"{student.display_name} - {doc.document_type} v{doc.version}",
            reason='Student document upload', description=f"Student uploaded {doc.document_type} ({doc.file_size} bytes).",
        )
        from apps.students.serializers import StudentDocumentSerializer
        return Response(StudentDocumentSerializer(doc).data, status=status.HTTP_201_CREATED)

    @action(detail=False, methods=['get'], url_path=r'me/documents/(?P<doc_id>[0-9a-fA-F-]{36})/download')
    def download_own_document(self, request, doc_id=None):
        from django.http import FileResponse, Http404
        from django.core.files.storage import default_storage
        student = self._get_owned_student(request)
        if student is None:
            return Response({'detail': 'Student profile not associated with this account.'}, status=status.HTTP_404_NOT_FOUND)
        doc = student.documents.filter(id=doc_id).first()
        if doc is None:
            raise Http404('Document not found.')
        if not default_storage.exists(doc.file_path):
            raise Http404('File missing on server.')
        fh = default_storage.open(doc.file_path, 'rb')
        from apps.common.http import no_store as _no_store
        return _no_store(FileResponse(fh, content_type=doc.mime_type or 'application/octet-stream', as_attachment=True, filename=f"{doc.document_type}{('.' + doc.file_path.rsplit('.', 1)[-1]) if '.' in (doc.file_path or '') else ''}"))

    @action(detail=False, methods=['delete'], url_path=r'me/documents/(?P<doc_id>[0-9a-fA-F-]{36})')
    def delete_own_document(self, request, doc_id=None):
        from django.core.files.storage import default_storage
        from rest_framework.exceptions import PermissionDenied
        if not user_has_role(request.user, 'STUDENT'):
            raise PermissionDenied('Only students may delete their own documents.')
        student = self._get_owned_student(request)
        if student is None:
            return Response({'detail': 'Student profile not associated with this account.'}, status=status.HTTP_404_NOT_FOUND)
        if student.profile_locked:
            raise PermissionDenied('Profile is locked permanently. Contact Admin Head for corrections.')
        doc = student.documents.filter(id=doc_id).first()
        if doc is None:
            return Response({'detail': 'Document not found.'}, status=status.HTTP_404_NOT_FOUND)
        try:
            if doc.file_path and default_storage.exists(doc.file_path):
                default_storage.delete(doc.file_path)
        except Exception:
            pass
        display = f"{student.display_name} - {doc.document_type} v{doc.version}"
        doc.delete()
        audit_log(
            request=request, actor=request.user, action=AuditLog.Action.UPDATE,
            target_type='StudentDocument', target_id=str(doc_id), target_display=display,
            reason='Student document deleted', description=f"Student deleted {display}.",
        )
        return Response({'detail': 'Document deleted.'}, status=status.HTTP_200_OK)

    @action(detail=True, methods=['get'], url_path='documents')
    def list_student_documents(self, request, pk=None):
        from apps.students.serializers import StudentDocumentSerializer
        student = self.get_object()
        if not self._can_view_student_docs(request.user, student):
            return Response({'detail': 'You do not have permission to view these documents.'}, status=status.HTTP_403_FORBIDDEN)
        docs = [d for d in student.documents.all().order_by('document_type', '-version')
                if self._can_view_doc(request.user, student, d.document_type)]
        return Response(StudentDocumentSerializer(docs, many=True).data, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='documents/upload')
    def upload_student_document(self, request, pk=None):
        from rest_framework.exceptions import PermissionDenied
        student = self.get_object()
        # Owner + Admin Head / Sysadmin only. Accountant/HOD/CT/Faculty and
        # other students cannot upload on behalf.
        if not self._can_upload_for(request.user, student):
            raise PermissionDenied('You do not have permission to upload for this student.')
        if user_has_role(request.user, 'STUDENT') and student.user_id != request.user.id:
            raise PermissionDenied('Students may only upload their own documents.')
        if student.profile_locked and student.user_id == request.user.id and not (
            request.user.is_superuser or user_has_role(request.user, 'SYSADMIN') or user_has_role(request.user, 'ADMIN_HEAD')
        ):
            raise PermissionDenied('Profile is locked permanently. Contact Admin Head for corrections.')
        doc_type = str(request.data.get('document_type') or '').strip().upper()
        uploaded_file = request.FILES.get('file')
        title = str(request.data.get('title') or '').strip()
        doc = self._save_student_document(student, doc_type, uploaded_file, title)
        audit_log(
            request=request, actor=request.user, action=AuditLog.Action.UPDATE,
            target_type='StudentDocument', target_id=str(doc.id), target_display=f"{student.display_name} - {doc.document_type} v{doc.version}",
            reason='Staff/student document upload', description=f"Uploaded {doc.document_type} ({doc.file_size} bytes) for {student.display_name}.",
        )
        from apps.students.serializers import StudentDocumentSerializer
        return Response(StudentDocumentSerializer(doc).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['get'], url_path=r'documents/(?P<doc_id>[0-9a-fA-F-]{36})/download')
    def download_student_document(self, request, pk=None, doc_id=None):
        from django.http import FileResponse, Http404
        from django.core.files.storage import default_storage
        student = self.get_object()
        doc = student.documents.filter(id=doc_id).first()
        if doc is None:
            raise Http404('Document not found.')
        if not self._can_view_doc(request.user, student, doc.document_type):
            return Response({'detail': 'You do not have permission to download this document.'}, status=status.HTTP_403_FORBIDDEN)
        if not default_storage.exists(doc.file_path):
            raise Http404('File missing on server.')
        audit_log(
            request=request, actor=request.user, action=AuditLog.Action.SENSITIVE_REVEAL,
            target_type='StudentDocument', target_id=str(doc.id), target_display=f"{student.display_name} - {doc.document_type} v{doc.version}",
            reason='Document download', description=f"Downloaded {doc.document_type} for {student.display_name}.",
        )
        fh = default_storage.open(doc.file_path, 'rb')
        from apps.common.http import no_store as _no_store_staff
        return _no_store_staff(FileResponse(fh, content_type=doc.mime_type or 'application/octet-stream', as_attachment=True, filename=f"{doc.document_type}{('.' + doc.file_path.rsplit('.', 1)[-1]) if '.' in (doc.file_path or '') else ''}"))

    @action(detail=True, methods=['delete'], url_path=r'documents/(?P<doc_id>[0-9a-fA-F-]{36})')
    def delete_student_document(self, request, pk=None, doc_id=None):
        from django.core.files.storage import default_storage
        from rest_framework.exceptions import PermissionDenied
        student = self.get_object()
        doc = student.documents.filter(id=doc_id).first()
        if doc is None:
            return Response({'detail': 'Document not found.'}, status=status.HTTP_404_NOT_FOUND)
        # Owner + Admin Head / Sysadmin: any doc. Accountant: ONLY allotment
        # letter reset. Nobody else may delete.
        if not self._can_delete_doc(request.user, student, doc):
            raise PermissionDenied('You do not have permission to delete this document. Accountant may reset only the allotment letter.')
        try:
            if doc.file_path and default_storage.exists(doc.file_path):
                default_storage.delete(doc.file_path)
        except Exception:
            pass
        display = f"{student.display_name} - {doc.document_type} v{doc.version}"
        doc.delete()
        audit_log(
            request=request, actor=request.user, action=AuditLog.Action.UPDATE,
            target_type='StudentDocument', target_id=str(doc_id), target_display=display,
            reason=request.data.get('reason', 'Document reset/deleted') if isinstance(request.data, dict) else 'Document reset/deleted',
            description=f"Deleted {display}.",
        )
        return Response({'detail': 'Document deleted.'}, status=status.HTTP_200_OK)

    # ─── ID-card export pack (HOD + College Admin) ────────────────────────
    # Read-only endpoints: summary page data + ZIP download described in
    # apps.students.id_card. Gating is enforced INSIDE the actions (list
    # routes never hit has_object_permission):
    # - 'student.id_card_export' is the explicit permission gate.
    # - HODs are pinned to their role-assigned department and FY cohort.
    # - COLLEGE_ADMIN / ADMIN_HEAD / SYSADMIN are college-wide and may select
    #   FY, DSE, or both across all departments.
    # Class teachers / faculty / accountants / students are denied.

    def _id_card_scope(self, params):
        """Return (department_ids, cohort, college_wide) or raise a 4xx."""
        from rest_framework.exceptions import PermissionDenied, ValidationError

        from apps.academic_structure.models import Department

        user = self.request.user
        if not user_has_permission(user, 'student.id_card_export'):
            raise PermissionDenied('You do not have permission to export ID card data.')

        scopes = get_user_scopes(user)
        roles = scopes['roles']
        college_wide = bool(
            scopes['is_system_wide']
            or 'ADMIN_HEAD' in roles
            or 'COLLEGE_ADMIN' in roles
        )

        if college_wide:
            dept_ids = None
            default_cohort = 'ALL'
        elif 'HOD' in roles:
            dept_ids = [d for d in scopes['department_ids'] if d]
            if not dept_ids:
                raise PermissionDenied(
                    'Your HOD role assignment has no department attached. '
                    'Contact the system administrator.')
            default_cohort = 'FY'
        else:
            raise PermissionDenied(
                'Only College Admin, HOD, Admin Head or Sysadmin may export ID card data.')

        cohort = params.get('cohort') or default_cohort
        if not college_wide and cohort != 'FY':
            raise ValidationError({'cohort': 'HOD exports are limited to first-year students.'})

        department_id = params.get('department_id')
        if department_id:
            department = Department.objects.filter(pk=department_id, is_active=True).first()
            if department is None:
                raise ValidationError({'department_id': 'Unknown department.'})
            if dept_ids is not None and department.id not in dept_ids:
                raise PermissionDenied(
                    'You can only export students from your assigned department.')
            dept_ids = [department.id]

        return dept_ids, cohort, college_wide

    @action(detail=False, methods=['get'], url_path='id-card-summary')
    def id_card_summary(self, request):
        """Lock/photo/signature status board for HOD or college-wide staff."""
        from apps.students.id_card import (
            build_summary, department_options, id_card_students, page_summary,
        )

        filters = IDCardFilters(data=request.query_params)
        filters.is_valid(raise_exception=True)
        params = filters.validated_data
        dept_ids, cohort, _ = self._id_card_scope(params)

        students = list(id_card_students(
            dept_ids, cohort=cohort, search=params.get('search', '')))
        payload = build_summary(students)
        payload['cohort'] = cohort
        payload['department_options'] = department_options(dept_ids)
        selected_department = params.get('department_id')
        payload['selected_department_id'] = (
            str(selected_department) if selected_department else '')

        wanted = params.get('export_status')
        if wanted:
            payload['students'] = [
                row for row in payload['students'] if row['export_status'] == wanted]
            payload['filtered'] = wanted

        # Apply status filtering before windowing so a filter never shows an
        # empty page just because matches lived beyond the first page.
        payload = page_summary(
            payload,
            page=params.get('page', 1),
            page_size=params.get('page_size', 500),
        )
        return Response(payload, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'], url_path='id-card-export')
    def id_card_export(self, request):
        """Download the ID-card data pack ZIP for the selected population."""
        import tempfile

        from django.http import FileResponse
        from rest_framework.exceptions import ValidationError

        from apps.common.http import no_store as _no_store
        from apps.students.id_card import id_card_students, write_export_zip

        filters = IDCardFilters(data=request.query_params)
        filters.is_valid(raise_exception=True)
        params = filters.validated_data
        dept_ids, cohort, college_wide = self._id_card_scope(params)

        students = list(id_card_students(
            dept_ids, cohort=cohort, search=params.get('search', '')))
        if not students:
            raise ValidationError({'detail': 'No students match the selected ID card filters.'})

        temp = tempfile.TemporaryFile()
        try:
            zip_name, report = write_export_zip(
                students, temp, cohort=cohort, include_all_rows=college_wide)
            audit_log(
                request=request, actor=request.user, action=AuditLog.Action.SENSITIVE_REVEAL,
                target_type='Student', target_id='ID_CARD_EXPORT',
                target_display=(
                    f"ID Card Export ({report['department_code']}/{report['cohort']})"),
                reason='ID card data pack download',
                description=(
                    f"Exported {report['included']} ID-card image packs and "
                    f"{report['excel_rows']} data rows for {report['cohort']} "
                    f"({report['department_code']}) as {zip_name}."
                ),
            )
        except Exception:
            temp.close()
            raise

        response = FileResponse(
            temp, content_type='application/zip', as_attachment=True, filename=zip_name)
        # CORS: the browser only surfaces listed headers to the SPA origin.
        response['Access-Control-Expose-Headers'] = (
            'Content-Disposition, X-Id-Card-Included, X-Id-Card-Skipped, '
            'X-Id-Card-Total, X-Id-Card-Rows')
        response['X-Id-Card-Included'] = str(report['included'])
        response['X-Id-Card-Skipped'] = str(report['skipped'])
        response['X-Id-Card-Total'] = str(report['total'])
        response['X-Id-Card-Rows'] = str(report['excel_rows'])
        return _no_store(response)

