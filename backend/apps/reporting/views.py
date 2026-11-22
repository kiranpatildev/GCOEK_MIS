from decimal import Decimal

from django.db.models import Case, Count, Exists, F, FilteredRelation, OuterRef, Q, Sum, Value, When
from django.db.models.functions import Coalesce, Greatest
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.academic_structure.models import AcademicYear, Department, Division
from apps.admissions.models import ImportBatch, StudentAdmission
from apps.audit.models import AuditLog
from apps.authentication.models import RoleAssignment
from apps.authentication.permissions import HasRolePermission
from apps.finance.models import PaymentLedger
from apps.students.models import Student
from apps.students.views import StudentDirectoryPagination


class OverviewFilters(serializers.Serializer):
    academic_year_id = serializers.PrimaryKeyRelatedField(queryset=AcademicYear.objects.all(), required=False)
    department_id = serializers.UUIDField(required=False)
    year_level = serializers.IntegerField(min_value=1, max_value=4, required=False)
    assessment = serializers.ChoiceField(choices=['set', 'unset'], required=False)
    search = serializers.CharField(required=False, max_length=150)


class CollegeOverview(APIView):
    permission_classes = [HasRolePermission]
    required_permission = 'college.overview'
    unpaid_list = False

    def get(self, request):
        filters = OverviewFilters(data=request.query_params)
        filters.is_valid(raise_exception=True)
        params = filters.validated_data
        year = params.get('academic_year_id') or AcademicYear.objects.order_by('-is_current', '-start_date').first()
        if year is None:
            raise ValidationError({'detail': 'Configure an academic year to view college statistics.'})

        # There is at most one current enrollment, assessment per year and ledger per year.
        # LEFT JOINs retain new students with no placement, assessment or payment.
        roster = Student.objects.filter(is_active=True).annotate(
            current=FilteredRelation('enrollments', condition=Q(enrollments__is_current=True)),
            assessment=FilteredRelation('fee_assessments', condition=Q(fee_assessments__academic_year=year)),
            ledger=FilteredRelation('payment_records', condition=Q(
                payment_records__academic_year=year, payment_records__total_fee_due__gt=0,
            )),
        )
        departments = Department.objects.order_by('name')
        if 'department_id' in params:
            departments = departments.filter(pk=params['department_id'])
            roster = roster.filter(current__department_id=params['department_id'])
        if 'year_level' in params:
            roster = roster.filter(current__semester__year_level=params['year_level'])

        paid = Q(ledger__status=PaymentLedger.PaymentStatus.PAID)
        if self.unpaid_list:
            # Explicit NULL case retains students with no receipt in the selected year.
            roster = roster.filter(Q(ledger__isnull=True) | ~paid)
            if 'assessment' in params:
                roster = roster.filter(assessment__isnull=params['assessment'] == 'unset')
            if term := params.get('search'):
                roster = roster.filter(Q(display_name__icontains=term) | Q(enrollment_no__icontains=term)
                                       | Q(application_id__icontains=term))
            roster = roster.values('id', 'display_name', 'enrollment_no', 'application_id',
                                   branch=F('current__department__code'),
                                   fee=F('assessment__total_fee')).order_by('display_name', 'id')
            pages = StudentDirectoryPagination()
            return pages.get_paginated_response(pages.paginate_queryset(roster, request, view=self))

        zero = Value(Decimal('0.00'))
        collected = Case(When(ledger__status__in=[PaymentLedger.PaymentStatus.PAID,
                                                  PaymentLedger.PaymentStatus.PARTIAL],
                              then=F('ledger__amount_paid')), default=zero)
        fee_due = Coalesce('ledger__total_fee_due', 'assessment__total_fee', zero)
        admissions = StudentAdmission.objects.filter(student_id=OuterRef('pk'), academic_year=year)
        rows = list(roster.order_by().values(branch=F('current__department__code')).annotate(
            students=Count('pk'), locked=Count('pk', filter=Q(profile_locked=True)),
            admitted=Count('pk', filter=Q(Exists(admissions)) | Q(admission_year=year)),
            unplaced=Count('pk', filter=Q(current__division__isnull=True)),
            assessed=Count('assessment__id'), paid=Count('pk', filter=paid),
            collected=Sum(collected), due=Sum(Greatest(fee_due - collected, zero)),
        ).order_by('branch'))
        metrics = ('students', 'locked', 'admitted', 'unplaced', 'assessed', 'paid', 'collected', 'due')
        totals = {metric: sum(row[metric] for row in rows) for metric in metrics}
        represented = {row['branch'] for row in rows}
        rows.extend(dict.fromkeys(metrics, 0) | {'branch': code} for code in
                    departments.values_list('code', flat=True) if code not in represented)
        for row in [totals, *rows]:
            row.update(unlocked=row['students'] - row['locked'], unpaid=row['students'] - row['paid'],
                       unassessed=row['students'] - row['assessed'])

        staffed = RoleAssignment.objects.filter(role__codename='HOD', status='ACTIVE', user__is_active=True,
                                                department_id=OuterRef('pk'))
        classes = Division.objects.filter(is_active=True, academic_year=year, department__in=departments)
        if 'year_level' in params:
            classes = classes.filter(semester__year_level=params['year_level'])
        recent = AuditLog.objects.filter(
            (Q(target_type='RoleAssignment', action__in=['ROLE_ASSIGN', 'ROLE_REVOKE']) &
             (Q(target_display__startswith='HOD:') | Q(target_display__endswith=' -> Faculty Member')))
            | Q(target_type='Division', description__startswith='Class teacher of ')
            | Q(target_type='Student', description__startswith='Student profile unlocked')
            | Q(target_type='User', action='PASSWORD_CHANGE', description__startswith='Student login password reset'),
        ).order_by('-timestamp').values('timestamp', 'actor_username', 'action', 'target_type', 'target_display')[:8]
        return Response({
            'academic_year_id': year.id, 'totals': totals, 'branches': rows,
            'missing_hods': list(departments.filter(~Exists(staffed)).values_list('code', flat=True)),
            'classes_without_teacher': classes.filter(class_teacher__isnull=True).count(),
            'imports': list(ImportBatch.objects.filter(academic_year=year).order_by('-created_at').values(
                'file_name', 'imported_rows', 'invalid_rows', 'failed_rows', 'conflict_rows', 'duplicate_rows')[:5]),
            'activity': list(recent),
        })
