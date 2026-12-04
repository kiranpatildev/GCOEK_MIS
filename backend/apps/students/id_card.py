"""
ID-card data pack generation for the HOD and College Admin portals.

Builds a read-only "ID Card Export" experience:

- A summary of the eligible students visible to the caller (lock state,
  photo/signature file status, cohort, department and academic placement), so
  staff can see who is ready and who still needs to upload / lock before an ID
  card can be made.
- A downloadable ZIP matching the institutional sample layout:

      ID_Card_Data_<DEPT>_<COHORT>_<YYYYMMDD>_<HHMMSS>.zip
      ├── ID_Card_Students_Data_<DEPT>_<COHORT>.xlsx
      └── FILES/
          └── <PRN>/
              ├── <PRN>_photo.<jpg|jpeg|png>
              └── <PRN>_sign.<jpg|jpeg|png>

Populations:
- HOD portal: first-year students of the HOD's department only.
- College Admin / Admin Head / Sysadmin: first-year + DSE students across all
  departments (or one department when filtered), with FY/DSE cohort filters.

Inclusion rules for image folders (deliberately strict — images are verified
on-disk at export time, never trusted from the lock flag alone):
- Only students whose profile is locked and whose PHOTO + SIGNATURE files are
  present are packaged under FILES/.
- The Excel sheet can either contain only fully-ready students (HOD mode) or
  every selected student with status columns (college-wide mode). This keeps
  the college data pack useful while never presenting an incomplete profile as
  ready for card printing.

Privacy policy: the Excel carries the informational fields stored about the
student (identity, contact, address, parents, board history, academic
placement). Aadhaar numbers and bank account details are encrypted PII and are
intentionally EXCLUDED from the export.
"""
import datetime
import io
import re
import zipfile

from django.core.files.storage import default_storage
from django.db.models import Exists, OuterRef, Prefetch, Q

from apps.academic_structure.models import Department
from apps.students.models import Student, StudentEnrollment

#: Documents that must physically exist for a student to be ID-card ready.
REQUIRED_IMAGE_TYPES = ('PHOTO', 'SIGNATURE')

COHORT_FY = 'FY'
COHORT_DSE = 'DSE'
COHORT_ALL = 'ALL'
COHORT_CHOICES = (COHORT_FY, COHORT_DSE, COHORT_ALL)
COHORT_LABELS = {
    COHORT_FY: 'First Year',
    COHORT_DSE: 'Direct Second Year',
    COHORT_ALL: 'First Year + DSE',
}

#: Excel sheet — the canonical first-9 columns mirror the institutional
#: sample (ID_Card_Students_Data_06_FY.xlsx), the rest extend it with every
#: informational field kept in the MIS. Aadhaar number/bank details are
#: excluded by policy (encrypted PII — see module docstring).
EXCEL_COLUMNS = [
    'Enroll No', 'App ID', 'Student Name', 'Department', 'Date of Birth',
    'Email', 'Mobile', 'Gender', 'Address',
    'Place of Birth', 'Marital Status', 'Blood Group', 'Category',
    'Religion', 'Nationality', 'Mother Tongue', 'Domicile State', 'ABC ID',
    'Village', 'Taluka', 'District', 'State', 'Pincode',
    'Father Name', 'Father Mobile', 'Father Occupation', 'Father Annual Income',
    'Mother Name',
    'SSC Board', 'SSC School', 'SSC Passing Year', 'SSC Seat No',
    'SSC Marks', 'SSC Percentage',
    'HSC/Diploma Level', 'HSC/Diploma Stream', 'HSC/Diploma Board',
    'HSC/Diploma College', 'HSC/Diploma Passing Year', 'HSC/Diploma Seat No',
    'HSC/Diploma Marks', 'HSC/Diploma Percentage',
    'Photo File', 'Signature File',
]

#: Extra columns appended only for the college-wide data sheet so the
#: recipient can see why a row has no image folder.
COLLEGE_EXTRA_COLUMNS = [
    'Cohort', 'Current Year Level', 'Division', 'Roll No', 'Admission Year',
    'Profile Locked', 'Export Status', 'Missing Items',
]


def _safe_token(value):
    """Filesystem-safe token (PRN / dept code) for archive paths / names."""
    token = re.sub(r'[^A-Za-z0-9_.-]', '_', str(value or '').strip())
    return token or 'UNKNOWN'


#: Control characters Excel/openpyxl refuses to store in a cell.
_ILLEGAL_CELL_CHARS = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')
#: Excel's hard limit for a single cell's text.
_MAX_CELL_TEXT = 32767


def _excel_safe(value):
    """Return ``value`` in a form openpyxl can write to a worksheet.

    Real data imported from other systems can carry invisible control
    characters (vertical tab, form feed, NUL...). openpyxl raises
    IllegalCharacterError for them, which used to abort the whole ID-card ZIP
    with a 500. Strip them and cap very long text so one bad row can never
    break the export.
    """
    if isinstance(value, str):
        return _ILLEGAL_CELL_CHARS.sub('', value)[:_MAX_CELL_TEXT]
    return value


def current_enrollment(student):
    """Return the student's current enrollment, using prefetched data when set."""
    stamped = getattr(student, '_current_enrollment', None)
    if stamped is not None:
        return stamped
    prefetched = getattr(student, 'current_enrollments', None)
    if prefetched is not None:
        return prefetched[0] if prefetched else None
    return (
        student.enrollments.filter(is_current=True)
        .select_related('department', 'semester', 'division', 'program', 'academic_year')
        .first()
    )


def student_cohort(student):
    """Return 'FY' or 'DSE' for a student row."""
    admission_type = str(student.admission_type or '').strip().upper()
    if student.is_direct_second_year or admission_type == COHORT_DSE:
        return COHORT_DSE
    enrollment = current_enrollment(student)
    if enrollment is not None and enrollment.semester_id and enrollment.semester.year_level == 1:
        return COHORT_FY
    return COHORT_FY if admission_type in ('', COHORT_FY, 'FIRST_YEAR') else admission_type


def id_card_students(department_ids, cohort=COHORT_FY, search=''):
    """
    Students for ID-card export, fully prefetched.

    Used by both the summary and the export actions so page and download
    always agree on the population ("Ready" count == FILES/ folder count).

    ``department_ids=None`` means college-wide (College Admin / Admin Head /
    Sysadmin) and applies no department filter. ``cohort`` is FY, DSE or ALL.
    DSE students are matched by the explicit lateral-entry flags and include
    every current year (not only first year).
    """
    if cohort not in COHORT_CHOICES:
        raise ValueError(f'Unsupported cohort: {cohort}')

    # Match on the student's CURRENT enrollment only. The old code chained
    # .filter(enrollments__is_current=True) with a second .filter() on the same
    # multi-valued relation; Django then joins `enrollments` twice, so a
    # student with a current year-2 enrollment plus a stale year-1 row was
    # counted as first-year (and a department filter could match an old
    # enrollment in another department). Exists() keeps both conditions on the
    # same current-enrollment row.
    current_enrollment = StudentEnrollment.objects.filter(
        student=OuterRef('pk'), is_current=True)
    if department_ids is not None:
        current_enrollment = current_enrollment.filter(
            department_id__in=department_ids)

    first_year = Exists(current_enrollment.filter(semester__year_level=1))
    has_current = Exists(current_enrollment)
    dse_flag = Q(is_direct_second_year=True) | Q(admission_type__iexact=COHORT_DSE)

    if cohort == COHORT_FY:
        qs = Student.objects.filter(first_year, is_active=True)
    elif cohort == COHORT_DSE:
        qs = Student.objects.filter(has_current, is_active=True).filter(dse_flag)
    else:
        qs = Student.objects.filter(
            Q(first_year) | (Q(has_current) & dse_flag),
            is_active=True,
        )

    term = str(search or '').strip()
    if term:
        qs = qs.filter(
            Q(display_name__icontains=term)
            | Q(first_name__icontains=term)
            | Q(last_name__icontains=term)
            | Q(enrollment_no__icontains=term)
            | Q(application_id__icontains=term)
            | Q(enrollments__roll_number__icontains=term)
        )

    return (
        qs.select_related('personal_details', 'admission_year')
        .prefetch_related(
            'guardians',
            'addresses',
            'board_records',
            'documents',  # Meta ordering (-version) keeps latest-first per type
            Prefetch(
                'enrollments',
                queryset=StudentEnrollment.objects.filter(is_current=True).select_related(
                    'department', 'semester', 'division', 'program', 'academic_year',
                ),
                to_attr='current_enrollments',
            ),
        )
        .distinct()
        .order_by('last_name', 'first_name', 'enrollment_no')
    )


def department_options(department_ids):
    """Active departments visible to the caller, for the filter dropdown."""
    qs = Department.objects.filter(is_active=True).order_by('code', 'name')
    if department_ids is not None:
        qs = qs.filter(id__in=department_ids)
    return [
        {'id': str(dept.id), 'code': dept.code, 'name': dept.name}
        for dept in qs
    ]


def latest_documents(student):
    """
    Latest-version PHOTO / SIGNATURE rows for the student.

    dicts prefer prefetched rows (zero extra queries); falls back to the
    latest row by version. dict keys: 'PHOTO', 'SIGNATURE' (may be None).
    """
    docs = {'PHOTO': None, 'SIGNATURE': None}
    for doc in student.documents.all():  # prefetched; ordering: -version
        key = doc.document_type
        if key in docs and docs[key] is None:
            docs[key] = doc
    return docs


def _file_on_disk(doc):
    """True when the document's stored file really exists (not just the row)."""
    if doc is None:
        return False
    try:
        return bool(doc.file_path) and default_storage.exists(doc.file_path)
    except Exception:
        return False


def doc_file_state(student, doc_type):
    """
    'OK' when a usable file is on disk for the type, else a state code.

    Codes: 'OK' | 'NO_IMAGE' (no upload row) | 'FILE_MISSING' (row exists
    but the underlying file is gone — e.g. media cleaned up incorrectly).
    """
    doc = latest_documents(student).get(doc_type)
    if doc is None:
        return 'NO_IMAGE'
    if _file_on_disk(doc):
        return 'OK'
    return 'FILE_MISSING'


def classify_student(student):
    """
    One student's export posture: READY / LOCKED_INCOMPLETE / PENDING plus
    the machine-readable reason tags the UI shows alongside each row.
    """
    if not student.profile_locked:
        return {
            'status': 'PENDING',
            'photo': 'UNKNOWN',
            'signature': 'UNKNOWN',
            'missing': ['PROFILE_LOCK'],
        }
    photo = doc_file_state(student, 'PHOTO')
    signature = doc_file_state(student, 'SIGNATURE')
    missing = []
    if photo != 'OK':
        missing.append('PHOTO')
    if signature != 'OK':
        missing.append('SIGNATURE')
    status = 'READY' if not missing else 'LOCKED_INCOMPLETE'
    return {'status': status, 'photo': photo, 'signature': signature, 'missing': missing}


def _row_snapshot(student):
    """Shared per-student fields for summary rows and Excel status columns."""
    enrollment = current_enrollment(student)
    personal = getattr(student, 'personal_details', None)
    division = enrollment.division if enrollment is not None else None
    cohort = student_cohort(student)
    return {
        'enrollment': enrollment,
        'personal': personal,
        'division': division,
        'cohort': cohort,
        'cohort_label': COHORT_LABELS.get(cohort, cohort),
        'department_code': (enrollment.department.code if enrollment is not None else '') or '',
        'department_name': (enrollment.department.name if enrollment is not None else '') or '',
        'program_code': (enrollment.program.code if enrollment is not None and enrollment.program else '') or '',
        'division_name': (division.name if division is not None else '') or '',
        'semester_number': (enrollment.semester.number if enrollment is not None else None),
        'year_level': (enrollment.semester.year_level if enrollment is not None else None),
        'roll_number': (enrollment.roll_number if enrollment is not None else '') or '',
        'admission_year_code': (
            enrollment.academic_year.code if enrollment is not None and enrollment.academic_year else ''
        ) or (student.admission_year.code if student.admission_year else ''),
        'email': (personal.student_email if personal is not None else '') or '',
        'mobile': (personal.student_mobile if personal is not None else '') or '',
    }


def build_summary(students):
    """
    Page payload for the ID-card screen: aggregate counters plus the
    per-student rows (sorted worst-offenders first: LOCKED_INCOMPLETE,
    then PENDING, then READY).
    """
    rows = []
    counts = {
        'total': 0, 'locked': 0, 'not_locked': 0, 'ready': 0,
        'locked_incomplete': 0, 'fy': 0, 'dse': 0,
    }
    order = {'LOCKED_INCOMPLETE': 0, 'PENDING': 1, 'READY': 2}
    departments = {}

    for student in students:
        state = classify_student(student)
        snapshot = _row_snapshot(student)
        counts['total'] += 1
        if student.profile_locked:
            counts['locked'] += 1
        else:
            counts['not_locked'] += 1
        if state['status'] == 'READY':
            counts['ready'] += 1
        elif state['status'] == 'LOCKED_INCOMPLETE':
            counts['locked_incomplete'] += 1
        if snapshot['cohort'] == COHORT_DSE:
            counts['dse'] += 1
        else:
            counts['fy'] += 1

        enrollment = snapshot['enrollment']
        if enrollment is not None and enrollment.department_id:
            departments[enrollment.department_id] = (
                enrollment.department.code or '', enrollment.department.name or '')

        rows.append({
            'id': str(student.id),
            'prn': student.enrollment_no or student.application_id or '',
            'display_name': student.display_name,
            'department_code': snapshot['department_code'],
            'department_name': snapshot['department_name'],
            'program_code': snapshot['program_code'],
            'cohort': snapshot['cohort'],
            'cohort_label': snapshot['cohort_label'],
            'division_name': snapshot['division_name'],
            'semester_number': snapshot['semester_number'],
            'year_level': snapshot['year_level'],
            'roll_number': snapshot['roll_number'],
            'admission_year_code': snapshot['admission_year_code'],
            'email': snapshot['email'],
            'mobile': snapshot['mobile'],
            'profile_locked': student.profile_locked,
            'profile_locked_at': (
                student.profile_locked_at.isoformat() if student.profile_locked_at else None),
            'photo_status': state['photo'],
            'signature_status': state['signature'],
            'missing': state['missing'],
            'export_status': state['status'],
        })

    rows.sort(key=lambda r: (order[r['export_status']], r['display_name'] or ''))
    return {
        'count': len(rows),
        'departments': [
            {'id': str(pk), 'code': code, 'name': name}
            for pk, (code, name) in sorted(departments.items(), key=lambda kv: kv[1][0])
        ],
        'stats': counts,
        'students': rows,
    }


def page_summary(payload, page=1, page_size=500):
    """
    Status-board pagination (§22 AGENTS.md): stats/departments stay global,
    only ``students`` is windowed. Page size is capped at 500 rows.
    """
    try:
        page = max(int(str(page)), 1)
    except (TypeError, ValueError):
        page = 1
    try:
        page_size = min(max(int(str(page_size)), 1), 500)
    except (TypeError, ValueError):
        page_size = 500
    start = (page - 1) * page_size
    windowed = dict(payload)
    windowed['students'] = payload['students'][start:start + page_size]
    windowed['page'] = page
    windowed['page_size'] = page_size
    windowed['num_pages'] = max(
        (payload['count'] + page_size - 1) // page_size, 1)
    return windowed


def _address_parts(student):
    """Permanent address row preferred; any saved row accepted (lock rule).

    Uses the prefetched rows (no extra DB query per student).
    """
    addresses = student.addresses.all()
    return next(
        (a for a in addresses if a.address_type == 'PERMANENT'),
        addresses[0] if addresses else None,
    )


def _xlsx_bytes(students, photo_map, include_status=False, packaged_ids=None):
    """Render the info sheet for the selected students (openpyxl, in memory)."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    columns = EXCEL_COLUMNS + (COLLEGE_EXTRA_COLUMNS if include_status else [])
    packaged_ids = (
        {student.id for student in students} if packaged_ids is None else set(packaged_ids)
    )

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = 'ID Card Data'

    header_font = Font(bold=True, color='FFFFFF')
    header_fill = PatternFill(start_color='1E3A8A', end_color='1E3A8A', fill_type='solid')
    for col_idx, label in enumerate(columns, start=1):
        cell = sheet.cell(row=1, column=col_idx, value=_excel_safe(label))
        cell.font = header_font
        cell.fill = header_fill
    sheet.freeze_panes = 'A2'

    row_no = 1
    for student in students:
        documents = photo_map.get(student.id)
        if documents is None:
            documents = latest_documents(student)
        snapshot = _row_snapshot(student)
        personal = snapshot['personal']
        address = _address_parts(student)
        guardians = {g.relationship: g for g in student.guardians.all()}
        father = guardians.get('FATHER')
        mother = guardians.get('MOTHER')
        ssc = next((b for b in student.board_records.all() if b.level == 'SSC'), None)
        senior = next(
            (b for b in student.board_records.all() if b.level in ('HSC', 'DIPLOMA')), None)
        enrollment = snapshot['enrollment']

        photo_doc = documents.get('PHOTO') if student.id in packaged_ids else None
        sign_doc = documents.get('SIGNATURE') if student.id in packaged_ids else None
        prn = _safe_token(student.enrollment_no or student.application_id or student.id)

        birth = ''
        if personal is not None and getattr(personal, 'date_of_birth', None):
            birth = personal.date_of_birth.strftime('%d-%m-%Y')

        address_text = ''
        if address is not None:
            address_text = ', '.join(p for p in (
                address.address_line_1, address.address_line_2, address.address_line_3,
                address.village, address.taluka, address.district, address.state,
                address.pincode,
            ) if str(p or '').strip())

        gender_map = {'MALE': 'M', 'FEMALE': 'F', 'OTHER': 'OTHER'}
        row_no += 1
        values = [
            student.enrollment_no or '',
            student.application_id or '',
            student.display_name or '',
            (enrollment.department.name if enrollment else '') or snapshot['department_name'],
            birth,
            (personal.student_email if personal is not None else '') or '',
            (personal.student_mobile if personal is not None else '') or '',
            gender_map.get(personal.gender, '') if personal is not None else '',
            address_text,
            (personal.place_of_birth if personal is not None else '') or '',
            (personal.marital_status if personal is not None else '') or '',
            (personal.blood_group if personal is not None else '') or '',
            (personal.caste if personal is not None else '') or '',
            (personal.religion if personal is not None else '') or '',
            (personal.nationality if personal is not None else '') or '',
            (personal.mother_tongue if personal is not None else '') or '',
            (personal.domicile_state if personal is not None else '') or '',
            (personal.abc_id if personal is not None else '') or '',
            (address.village if address is not None else '') or '',
            (address.taluka if address is not None else '') or '',
            (address.district if address is not None else '') or '',
            (address.state if address is not None else '') or '',
            (address.pincode if address is not None else '') or '',
            (father.name if father is not None else '') or '',
            (father.mobile if father is not None else '') or '',
            (father.occupation if father is not None else '') or '',
            (str(father.annual_income) if father is not None and father.annual_income is not None else '') or '',
            (mother.name if mother is not None else '') or '',
            (ssc.board if ssc is not None else '') or '',
            (ssc.school_college if ssc is not None else '') or '',
            (ssc.passing_year if ssc is not None else '') or '',
            (ssc.seat_no if ssc is not None else '') or '',
            (ssc.marks_obtained if ssc is not None else '') or '',
            (ssc.percentage if ssc is not None else '') or '',
            (senior.level if senior is not None else '') or '',
            (senior.stream if senior is not None else '') or '',
            (senior.board if senior is not None else '') or '',
            (senior.school_college if senior is not None else '') or '',
            (senior.passing_year if senior is not None else '') or '',
            (senior.seat_no if senior is not None else '') or '',
            (senior.marks_obtained if senior is not None else '') or '',
            (senior.percentage if senior is not None else '') or '',
            f'{prn}_photo.{_safe_token(photo_doc.file_path.rsplit(".", 1)[-1]) if photo_doc is not None else ""}'.rstrip('.'),
            f'{prn}_sign.{_safe_token(sign_doc.file_path.rsplit(".", 1)[-1]) if sign_doc is not None else ""}'.rstrip('.'),
        ]
        if include_status:
            state = classify_student(student)
            values.extend([
                snapshot['cohort_label'],
                snapshot['year_level'] if snapshot['year_level'] is not None else '',
                snapshot['division_name'],
                snapshot['roll_number'],
                snapshot['admission_year_code'],
                'Yes' if student.profile_locked else 'No',
                state['status'],
                ', '.join(state['missing']),
            ])
        for col_idx, value in enumerate(values, start=1):
            sheet.cell(row=row_no, column=col_idx, value=_excel_safe(value))

    # Reasonable column widths (bounded so nothing becomes a megabyte-wide monolith).
    for col_idx, label in enumerate(columns, start=1):
        width = max(len(str(label)) + 2, 12)
        sheet.column_dimensions[get_column_letter(col_idx)].width = min(width, 42)

    out = io.BytesIO()
    workbook.save(out)
    return out.getvalue()


def _dept_token(students):
    codes = sorted({
        snapshot['department_code'].upper()
        for snapshot in (_row_snapshot(student) for student in students)
        if snapshot['department_code']
    })
    return _safe_token(codes[0]) if len(codes) == 1 else 'ALL'


def _cohort_token(cohort):
    return 'FY_DSE' if cohort == COHORT_ALL else _safe_token(cohort)


def _skipped_reason(state):
    return {
        'reason': state['status'],
        'missing': state['missing'],
    }


def write_export_zip(students, target, cohort=COHORT_FY, include_all_rows=False):
    """
    Write the ID-card ZIP to an open binary file object.

    Returns ``(zip_name, report)``. The caller can stream a temporary file to
    the browser instead of holding the whole archive in memory.

    ``include_all_rows``:
      - False (HOD mode): Excel contains only fully-ready students; image
        folders contain the same set.
      - True (college-wide mode): Excel contains every selected student with
        status columns; image folders still contain only fully-ready profiles.
    """
    students = list(students)
    states = {student.id: classify_student(student) for student in students}
    ready = [student for student in students if states[student.id]['status'] == 'READY']
    excel_students = students if include_all_rows else ready
    photo_map = {student.id: latest_documents(student) for student in excel_students}
    packaged_ids = {student.id for student in ready}

    excel_bytes = _xlsx_bytes(
        excel_students,
        photo_map,
        include_status=include_all_rows,
        packaged_ids=packaged_ids,
    )

    dept_token = _dept_token(students)
    cohort_token = _cohort_token(cohort)
    now = datetime.datetime.now().strftime('%Y%m%d_%H%M%S')
    excel_name = f'ID_Card_Students_Data_{dept_token}_{cohort_token}.xlsx'
    zip_name = f'ID_Card_Data_{dept_token}_{cohort_token}_{now}.zip'

    packed_ids = set()
    file_errors = {}
    with zipfile.ZipFile(target, 'w', zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(excel_name, excel_bytes)
        for student in ready:
            documents = photo_map.get(student.id) or latest_documents(student)
            prn = _safe_token(student.enrollment_no or student.application_id or student.id)
            payloads = []
            try:
                for doc_type, label in (('PHOTO', 'photo'), ('SIGNATURE', 'sign')):
                    doc = documents.get(doc_type)
                    if doc is None or not _file_on_disk(doc):
                        raise FileNotFoundError(f'{doc_type} file missing')
                    ext = (
                        _safe_token(doc.file_path.rsplit('.', 1)[-1])
                        if '.' in (doc.file_path or '') else 'jpg'
                    )
                    with default_storage.open(doc.file_path, 'rb') as stored:
                        payloads.append((f'FILES/{prn}/{prn}_{label}.{ext}', stored.read()))
            except Exception:
                # Never write half a student pack; report the raced-away file.
                file_errors[student.id] = 'FILE_MISSING'
                continue
            for archive_name, payload in payloads:
                archive.writestr(archive_name, payload)
            packed_ids.add(student.id)

    skipped_students = []
    for student in students:
        if student.id in packed_ids:
            continue
        state = states[student.id]
        snapshot = _row_snapshot(student)
        reason = _skipped_reason(state)
        if student.id in file_errors:
            reason = {'reason': 'FILE_MISSING', 'missing': list(REQUIRED_IMAGE_TYPES)}
        skipped_students.append({
            'prn': student.enrollment_no or student.application_id or '',
            'name': student.display_name,
            'department_code': snapshot['department_code'],
            'cohort': snapshot['cohort'],
            **reason,
        })

    report = {
        'included': len(packed_ids),
        'skipped': len(students) - len(packed_ids),
        'total': len(students),
        'excel_rows': len(excel_students),
        'skipped_students': skipped_students,
        'excel_name': excel_name,
        'zip_name': zip_name,
        'department_code': dept_token,
        'cohort': cohort_token,
    }
    try:
        target.seek(0)
    except Exception:
        pass
    return zip_name, report


def build_export_zip(students, cohort=COHORT_FY, include_all_rows=False):
    """In-memory helper used by tests and small callers."""
    buffer = io.BytesIO()
    zip_name, report = write_export_zip(
        students, buffer, cohort=cohort, include_all_rows=include_all_rows)
    return zip_name, buffer.getvalue(), report
