from rest_framework import viewsets, status
from rest_framework.response import Response
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from django.http import Http404
from rest_framework.exceptions import NotFound, NotAuthenticated, PermissionDenied
from django.db import transaction, models
from django.db.models import Q
from django.utils import timezone
from datetime import datetime, timedelta


from .models import LeavePolicy, FacultyLeave, ClassSubstitution, Notification, HostelLeaveRequest
from .serializers import (
    LeavePolicySerializer, FacultyLeaveSerializer,
    ClassSubstitutionSerializer, NotificationSerializer, HostelLeaveRequestSerializer
)
from .permissions import (
    LeavePolicyPermission, FacultyLeavePermission,
    ClassSubstitutionPermission, NotificationPermission
)
from users.models import User
from institution.models import Department, AcademicYear, Semester, Section, Batch
from schedule.models import Day, Period, AcademicCalendarEvent
from timetable.models import ClassTimetable
from subject.models import Subject



class AdminWriteMixin:
    """Provides standard exception handling and user auditing for creation and updates."""

    def handle_exception(self, exc):
        if isinstance(exc, (Http404, NotFound)):
            return Response({
                "code": 404,
                "message": f"{getattr(self, 'model_label', 'Resource')} not found"
            }, status=status.HTTP_404_NOT_FOUND)

        if isinstance(exc, NotAuthenticated):
            return Response({
                "code": 401,
                "message": "You don't have access to this resource."
            }, status=status.HTTP_401_UNAUTHORIZED)

        if isinstance(exc, PermissionDenied):
            return Response({
                "code": 403,
                "message": "You don't have access to this resource."
            }, status=status.HTTP_403_FORBIDDEN)

        return super().handle_exception(exc)

    def perform_create(self, serializer):
        user = self.request.user if self.request.user and self.request.user.is_authenticated else None
        serializer.save(created_by=user, updated_by=user)

    def perform_update(self, serializer):
        user = self.request.user if self.request.user and self.request.user.is_authenticated else None
        serializer.save(updated_by=user)


def _broadcast_realtime(payload, event_name, target_user_id=None):
    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer
        channel_layer = get_channel_layer()
        if channel_layer:
            async_to_sync(channel_layer.group_send)(
                'realtime_updates',
                {
                    'type': 'broadcast_update',
                    'data': {
                        'event': event_name,
                        'model': 'Leave',
                        'target_user_id': target_user_id,
                        'payload': payload
                    }
                }
            )
    except Exception:
        pass


def _notify_department_hods_for_approval(leave_app, sub_summary=None):
    from common.push_service import send_push_notification
    applicant_name = leave_app.applicant.name or leave_app.applicant.username
    dept = leave_app.department
    dept_code = dept.department_code if dept else ''

    # Strictly find HODs belonging to this department
    hod_qs = User.objects.filter(
        status='ACTIVE'
    ).filter(
        Q(hod_departments=dept) |
        Q(user_details__department=dept, role__role_name__iexact='HOD')
    ).exclude(id=leave_app.applicant.id).distinct()

    # Fallback to Admin / Principal only if no department HOD configured
    if not hod_qs.exists():
        hod_qs = User.objects.filter(
            status='ACTIVE',
            role__role_name__in=['ADMIN', 'ADMINISTRATOR', 'PRINCIPAL']
        ).exclude(id=leave_app.applicant.id).distinct()

    date_str = f"{leave_app.from_date.strftime('%d-%m-%Y')}"
    if leave_app.from_date != leave_app.to_date:
        date_str += f" to {leave_app.to_date.strftime('%d-%m-%Y')}"

    leave_type_label = leave_app.get_leave_type_display()

    if sub_summary:
        body_text = (
            f"{applicant_name} ({dept_code}) requested {leave_type_label} for {date_str}.\n"
            f"All class substitutions accepted:\n{sub_summary}\n\n"
            f"Please review and approve."
        )
    else:
        body_text = (
            f"{applicant_name} ({dept_code}) requested {leave_type_label} for {date_str}.\n"
            f"Reason: {leave_app.reason}\n\n"
            f"Please review and approve."
        )

    for hod in hod_qs:
        Notification.objects.create(
            user=hod,
            sender=leave_app.applicant,
            title=f"Leave Approval Required: {applicant_name}",
            message=body_text,
            notification_type='LEAVE_APPROVAL_REQUEST',
            related_leave=leave_app,
            created_by=leave_app.applicant,
            updated_by=leave_app.applicant
        )
        _broadcast_realtime({'leave_id': leave_app.id}, 'notification_received', target_user_id=hod.id)
        try:
            send_push_notification(
                user=hod,
                title=f"Leave Approval Required: {applicant_name}",
                body=f"{applicant_name} ({dept_code}) requested {leave_type_label} ({date_str}).",
                data={'type': 'leave_approval', 'leave_id': str(leave_app.id)}
            )
        except Exception:
            pass


def _notify_principals_for_approval(leave_app, recommended_by=None, sub_summary=None):
    from common.push_service import send_push_notification
    applicant_name = leave_app.applicant.name or leave_app.applicant.username
    dept = leave_app.department
    dept_code = dept.department_code if dept else ''

    # Strictly find Principal and Vice Principal users
    principal_qs = User.objects.filter(
        status='ACTIVE'
    ).filter(
        Q(role__role_name__icontains='PRINCIPAL') |
        Q(role__role_name__in=['PRINCIPAL', 'VICE_PRINCIPAL', 'VICE PRINCIPAL', 'Principal', 'Vice Principal', 'Vice_Principal'])
    ).exclude(id=leave_app.applicant.id).distinct()

    # Fallback to Admin / Superuser if neither Principal nor VP is registered
    if not principal_qs.exists():
        principal_qs = User.objects.filter(
            status='ACTIVE',
            role__role_name__in=['ADMIN', 'ADMINISTRATOR']
        ).exclude(id=leave_app.applicant.id).distinct()

    date_str = f"{leave_app.from_date.strftime('%d-%m-%Y')}"
    if leave_app.from_date != leave_app.to_date:
        date_str += f" to {leave_app.to_date.strftime('%d-%m-%Y')}"

    leave_type_label = leave_app.get_leave_type_display()

    if recommended_by:
        rec_name = recommended_by.name or recommended_by.username
        rec_role = getattr(recommended_by.role, 'role_name', 'HOD')
        header_title = f"Leave Approval Required: {applicant_name}"
        body_text = (
            f"{applicant_name} ({dept_code}) requested {leave_type_label} for {date_str}.\n"
            f"Approved/Recommended by {rec_role} ({rec_name}).\n"
            f"Reason: {leave_app.reason}\n\n"
            f"Please review and grant final approval."
        )
        push_body = f"{applicant_name} ({dept_code}) leave ({date_str}) recommended by HOD {rec_name}. Approval required."
    else:
        # HOD applying directly or direct escalation
        header_title = f"HOD Leave Approval Required: {applicant_name}"
        sub_info = f"\nSubstitutions:\n{sub_summary}\n" if sub_summary else ""
        body_text = (
            f"HOD {applicant_name} ({dept_code}) has applied for {leave_type_label} from {date_str}.\n"
            f"{sub_info}"
            f"Reason: {leave_app.reason}\n\n"
            f"Please review and grant approval."
        )
        push_body = f"HOD {applicant_name} ({dept_code}) applied for {leave_type_label} ({date_str}). Approval required."

    for p in principal_qs:
        Notification.objects.create(
            user=p,
            sender=recommended_by or leave_app.applicant,
            title=header_title,
            message=body_text,
            notification_type='LEAVE_APPROVAL_REQUEST',
            related_leave=leave_app,
            created_by=leave_app.applicant,
            updated_by=leave_app.applicant
        )
        _broadcast_realtime({'leave_id': leave_app.id}, 'notification_received', target_user_id=p.id)
        try:
            send_push_notification(
                user=p,
                title=header_title,
                body=push_body,
                data={'type': 'leave_approval', 'leave_id': str(leave_app.id), 'stage': 'principal'}
            )
        except Exception:
            pass


class LeavePolicyViewSet(AdminWriteMixin, viewsets.ModelViewSet):
    queryset = LeavePolicy.objects.select_related('academic_year', 'created_by', 'created_by__role', 'updated_by', 'updated_by__role').all().order_by('-id')
    serializer_class = LeavePolicySerializer
    permission_classes = [LeavePolicyPermission]
    model_label = "Leave Policy"

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        return Response({"code": 200, "message": "Leave policies listed successfully", "data": response.data}, status=status.HTTP_200_OK)

    def create(self, request, *args, **kwargs):
        response = super().create(request, *args, **kwargs)
        _broadcast_realtime(response.data.get('data'), 'leave_policy_updated')
        return Response({"code": 201, "message": "Leave policy created successfully", "data": response.data}, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        response = super().update(request, *args, **kwargs)
        _broadcast_realtime(response.data.get('data'), 'leave_policy_updated')
        return Response({"code": 200, "message": "Leave policy updated successfully", "data": response.data}, status=status.HTTP_200_OK)


class FacultyLeaveViewSet(AdminWriteMixin, viewsets.ModelViewSet):
    queryset = FacultyLeave.objects.select_related(
        'applicant', 'department', 'academic_year',
        'created_by', 'created_by__role', 'updated_by', 'updated_by__role'
    ).prefetch_related(
        'substitutions', 'substitutions__period', 'substitutions__day',
        'substitutions__original_faculty', 'substitutions__substitute_faculty',
        'substitutions__department', 'substitutions__batch',
        'substitutions__section', 'substitutions__subject'
    ).all().order_by('-id')
    serializer_class = FacultyLeaveSerializer
    permission_classes = [FacultyLeavePermission]
    model_label = "Faculty Leave"

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if not user or not user.is_authenticated:
            return qs.none()

        role = getattr(user.role, 'role_name', '').upper() if hasattr(user, 'role') and user.role else ''
        
        # Admins & Principals see all leaves
        if getattr(user, 'is_superuser', False) or getattr(user, 'is_staff', False) or role in ['ADMIN', 'ADMINISTRATOR', 'PRINCIPAL', 'VICE_PRINCIPAL']:
            return qs


        # HOD sees department leaves
        if role == 'HOD':
            dept_ids = list(user.hod_departments.values_list('id', flat=True))
            if hasattr(user, 'user_details') and user.user_details.exists():
                u_dept = user.user_details.first().department
                if u_dept and u_dept.id not in dept_ids:
                    dept_ids.append(u_dept.id)
            if dept_ids:
                return qs.filter(department_id__in=dept_ids)
            return qs

        # Faculty sees own leaves
        return qs.filter(applicant=user)

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        return Response({"code": 200, "message": "Leave applications listed successfully", "data": response.data}, status=status.HTTP_200_OK)

    @transaction.atomic
    def create(self, request, *args, **kwargs):
        from common.push_service import send_push_notification
        data = request.data
        user = request.user

        from_date_str = data.get('from_date')
        to_date_str = data.get('to_date') or (from_date_str if data.get('leave_type') == 'PERMISSION' else None)
        leave_type = data.get('leave_type')
        from_time_str = data.get('from_time')
        to_time_str = data.get('to_time')
        reason = data.get('reason', '').strip()
        substitutions_input = data.get('substitutions', [])

        if not from_date_str or not to_date_str:
            return Response({"code": 400, "message": "From date and To date are required."}, status=status.HTTP_400_BAD_REQUEST)

        if not leave_type or not reason:
            return Response({"code": 400, "message": "Leave type and reason are required."}, status=status.HTTP_400_BAD_REQUEST)

        t_from = None
        t_to = None
        if leave_type == 'PERMISSION':
            if not from_time_str or not to_time_str:
                return Response({"code": 400, "message": "From time and To time are required for Hourly Permission."}, status=status.HTTP_400_BAD_REQUEST)
            for fmt in ('%H:%M', '%H:%M:%S'):
                try:
                    if t_from is None:
                        t_from = datetime.strptime(str(from_time_str).strip(), fmt).time()
                except ValueError:
                    pass
                try:
                    if t_to is None:
                        t_to = datetime.strptime(str(to_time_str).strip(), fmt).time()
                except ValueError:
                    pass
            if t_from is None or t_to is None:
                return Response({"code": 400, "message": "Invalid time format. Use HH:MM."}, status=status.HTTP_400_BAD_REQUEST)
            if t_to <= t_from:
                return Response({"code": 400, "message": "To time must be after From time."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            d_from = datetime.strptime(from_date_str, '%Y-%m-%d').date()
            d_to = datetime.strptime(to_date_str, '%Y-%m-%d').date()
        except ValueError:
            return Response({"code": 400, "message": "Invalid date format. Use YYYY-MM-DD."}, status=status.HTTP_400_BAD_REQUEST)

        if d_to < d_from:
            return Response({"code": 400, "message": "To date must be after or equal to From date."}, status=status.HTTP_400_BAD_REQUEST)

        # 1. Enforce single-day restriction for Half-Day and Permissions
        if leave_type in ['HALF_DAY_FN', 'HALF_DAY_AN', 'PERMISSION']:
            if d_from != d_to:
                label = "Half Day" if "HALF" in leave_type else "Hourly Permission"
                return Response({
                    "code": 400,
                    "message": f"{label} can only be applied for a single day. From Date and To Date must be the same."
                }, status=status.HTTP_400_BAD_REQUEST)

        # Auto calculate total working days (excluding weekends & full-day calendar holidays unless overridden by day order)
        if leave_type in ['HALF_DAY_FN', 'HALF_DAY_AN']:
            total_days = 0.5
        elif leave_type == 'PERMISSION':
            total_days = 0.2
        else:
            working_days = 0
            curr_day = d_from
            while curr_day <= d_to:
                cal_evt = AcademicCalendarEvent.objects.filter(date=curr_day).first()
                if cal_evt and cal_evt.event_type in ['HOLIDAY', 'SUSPENSION'] and cal_evt.session_scope == 'FULL_DAY':
                    curr_day += timedelta(days=1)
                    continue
                if cal_evt and cal_evt.event_type in ['DAY_ORDER', 'DAY_ORDER_SWAP'] and cal_evt.target_day:
                    working_days += 1
                elif curr_day.weekday() not in (5, 6):  # 5 = Saturday, 6 = Sunday
                    working_days += 1
                curr_day += timedelta(days=1)

            if working_days == 0:
                return Response({
                    "code": 400,
                    "message": "Selected date range contains no working days (all dates are weekends or holidays)."
                }, status=status.HTTP_400_BAD_REQUEST)
            total_days = float(working_days)

        # Active Academic Year
        acad_year = AcademicYear.objects.filter(is_display=True).first() or AcademicYear.objects.filter(is_active=True).first()

        # 2. Check for Overlapping / Duplicate Leave Application on the same dates
        overlapping_leaves = FacultyLeave.objects.filter(
            applicant=user,
            status__in=['PENDING_SUBSTITUTION', 'PENDING_APPROVAL', 'PENDING_PRINCIPAL_APPROVAL', 'APPROVED'],
            from_date__lte=d_to,
            to_date__gte=d_from
        )

        for ex in overlapping_leaves:
            is_same_day = (ex.from_date == ex.to_date == d_from == d_to)
            is_non_conflicting_half_days = (
                is_same_day and
                (
                    (ex.leave_type == 'HALF_DAY_FN' and leave_type in ['HALF_DAY_AN', 'PERMISSION']) or
                    (ex.leave_type == 'HALF_DAY_AN' and leave_type in ['HALF_DAY_FN', 'PERMISSION']) or
                    (ex.leave_type == 'PERMISSION' and leave_type in ['HALF_DAY_FN', 'HALF_DAY_AN'])
                )
            )

            if not is_non_conflicting_half_days:
                ex_from = ex.from_date.strftime('%d-%m-%Y')
                ex_to = ex.to_date.strftime('%d-%m-%Y')
                date_range_label = ex_from if ex_from == ex_to else f"{ex_from} to {ex_to}"
                return Response({
                    "code": 400,
                    "message": (
                        f"You already have an active/approved {ex.get_leave_type_display()} application "
                        f"({ex.status.replace('_', ' ')}) for {date_range_label}. "
                        f"Cannot apply for duplicate or overlapping dates."
                    )
                }, status=status.HTTP_400_BAD_REQUEST)

        # 3. Leave Policy Quota Check (CL, OD, Permission)
        balances = self._get_policy_and_balances(user, acad_year, ref_date=d_from)

        if leave_type in ['FULL_DAY', 'HALF_DAY_FN', 'HALF_DAY_AN']:
            cl_info = balances['cl']
            if not cl_info['unlimited'] and (cl_info['used'] + total_days > cl_info['total']):
                rem = cl_info['remaining']
                period_adj = 'monthly' if cl_info['period'] == 'MONTHLY' else 'yearly'
                msg = (
                    f"You requested {total_days:g} day(s) of Casual Leave (CL), but only {rem:g} day(s) remain out of your {cl_info['total']:g}-day {period_adj} limit."
                    if cl_info['total'] > 0
                    else "Casual Leave (CL) quota is 0 or no active leave policy is configured for this academic year."
                )
                return Response({"code": 400, "message": msg}, status=status.HTTP_400_BAD_REQUEST)

        elif leave_type == 'OD':
            od_info = balances['od']
            if not od_info['unlimited'] and (od_info['used'] + total_days > od_info['total']):
                rem = od_info['remaining']
                period_adj = 'monthly' if od_info['period'] == 'MONTHLY' else 'yearly'
                msg = (
                    f"You requested {total_days:g} day(s) of On Duty (OD), but only {rem:g} day(s) remain out of your {od_info['total']:g}-day {period_adj} limit."
                    if od_info['total'] > 0
                    else "On Duty (OD) quota is 0 or no active leave policy is configured for this academic year."
                )
                return Response({"code": 400, "message": msg}, status=status.HTTP_400_BAD_REQUEST)

        elif leave_type == 'PERMISSION':
            perm_info = balances['permissions']
            if not perm_info['unlimited'] and (perm_info['used'] + 1 > perm_info['total']):
                rem = perm_info['remaining']
                period_label = 'this month' if perm_info['period'] == 'MONTHLY' else 'this academic year'
                period_adj = 'monthly' if perm_info['period'] == 'MONTHLY' else 'yearly'
                msg = (
                    f"Hourly permissions limit reached for {period_label}. You have {rem} permission(s) remaining out of your {perm_info['total']} {period_adj} limit."
                    if perm_info['total'] > 0
                    else "Hourly permissions quota is 0 or no active leave policy is configured for this academic year."
                )
                return Response({"code": 400, "message": msg}, status=status.HTTP_400_BAD_REQUEST)

        # 4. Check affected class timetable slots & enforce complete substitution
        affected_count = 0
        curr_d = d_from
        while curr_d <= d_to:
            c_evt = AcademicCalendarEvent.objects.filter(date=curr_d).first()
            if not (c_evt and c_evt.event_type in ['HOLIDAY', 'SUSPENSION'] and c_evt.session_scope == 'FULL_DAY'):
                d_c = curr_d.strftime('%A').upper()[:3]
                if c_evt and c_evt.event_type in ['DAY_ORDER', 'DAY_ORDER_SWAP'] and c_evt.target_day:
                    d_c = c_evt.target_day.day_code.upper()[:3]
                d_obj = Day.objects.filter(day_code__iexact=d_c).first()
                if d_obj:
                    tt_qs = ClassTimetable.objects.filter(faculty=user, day=d_obj)
                    if leave_type == 'HALF_DAY_FN':
                        tt_qs = tt_qs.filter(period__period_no__lte=4)
                    elif leave_type == 'HALF_DAY_AN':
                        tt_qs = tt_qs.filter(period__period_no__gt=4)
                    elif leave_type == 'PERMISSION' and t_from and t_to:
                        tt_qs = tt_qs.filter(period__start_time__lt=t_to, period__end_time__gt=t_from)
                    affected_count += tt_qs.count()
            curr_d += timedelta(days=1)

        valid_subs = [s for s in substitutions_input if s.get('substitute_faculty_id')]
        if affected_count > 0 and len(valid_subs) < affected_count:
            return Response({
                "code": 400,
                "message": f"You have {affected_count} class timetable slot(s) requiring substitution. You must assign a substitute faculty for all {affected_count} slot(s)."
            }, status=status.HTTP_400_BAD_REQUEST)

        # Identify applicant's primary department
        dept = None
        if hasattr(user, 'hod_departments') and user.hod_departments.exists():
            dept = user.hod_departments.first()
        elif hasattr(user, 'user_details') and user.user_details.exists() and user.user_details.first().department:
            dept = user.user_details.first().department

        if not dept:
            dept = Department.objects.first()

        # Check if applicant is an HOD
        is_applicant_hod = (
            getattr(user.role, 'role_name', '').upper() == 'HOD' or
            (hasattr(user, 'hod_departments') and user.hod_departments.exists())
        )

        if len(valid_subs) > 0:
            initial_status = 'PENDING_SUBSTITUTION'
        else:
            # If applicant is HOD, pass straight to Principal / Vice Principal
            initial_status = 'PENDING_PRINCIPAL_APPROVAL' if is_applicant_hod else 'PENDING_APPROVAL'

        leave_app = FacultyLeave.objects.create(
            applicant=user,
            department=dept,
            academic_year=acad_year,
            leave_type=leave_type,
            from_date=d_from,
            to_date=d_to,
            from_time=t_from,
            to_time=t_to,
            total_days=total_days,
            reason=reason,
            status=initial_status,
            created_by=user,
            updated_by=user
        )

        # Create substitutions and inbox notifications
        created_subs = []
        for sub_item in valid_subs:
            sub_fac_id = sub_item.get('substitute_faculty_id')
            if not sub_fac_id:
                continue

            try:
                sub_fac = User.objects.get(id=sub_fac_id)
            except User.DoesNotExist:
                continue

            sub_date = datetime.strptime(sub_item.get('date'), '%Y-%m-%d').date()
            period_inst = Period.objects.get(id=sub_item.get('period_id'))
            day_inst = Day.objects.get(id=sub_item.get('day_id'))

            class_tt = None
            if sub_item.get('class_timetable_id'):
                class_tt = ClassTimetable.objects.filter(id=sub_item.get('class_timetable_id')).first()

            sub_dept = Department.objects.get(id=sub_item.get('department_id'))
            sub_batch = Batch.objects.get(id=sub_item.get('batch_id'))
            sub_sem = Semester.objects.get(id=sub_item.get('semester_id'))
            sub_sec = Section.objects.get(id=sub_item.get('section_id'))
            sub_subj = Subject.objects.filter(id=sub_item.get('subject_id')).first() if sub_item.get('subject_id') else None

            sub_obj = ClassSubstitution.objects.create(
                leave_application=leave_app,
                date=sub_date,
                period=period_inst,
                day=day_inst,
                original_faculty=user,
                substitute_faculty=sub_fac,
                class_timetable=class_tt,
                department=sub_dept,
                batch=sub_batch,
                semester=sub_sem,
                section=sub_sec,
                subject=sub_subj,
                status='PENDING',
                created_by=user,
                updated_by=user
            )
            created_subs.append(sub_obj)

            # Create Notification in Header Inbox for substitute faculty
            applicant_name = user.name or user.username
            p_time = f"{period_inst.start_time.strftime('%I:%M %p')}"
            notif_msg = (
                f"{applicant_name} has requested you to substitute for Period {period_inst.period_no} ({p_time}) "
                f"on {sub_date.strftime('%d-%m-%Y')} for {sub_dept.short_name or sub_dept.department_code} (Sec {sub_sec.sections})."
            )

            Notification.objects.create(
                user=sub_fac,
                sender=user,
                title="Class Substitution Request",
                message=notif_msg,
                notification_type='SUBSTITUTION_REQUEST',
                related_substitution=sub_obj,
                related_leave=leave_app,
                created_by=user,
                updated_by=user
            )

            _broadcast_realtime({'substitution_id': sub_obj.id}, 'notification_received', target_user_id=sub_fac.id)
            try:
                send_push_notification(
                    user=sub_fac,
                    title="Class Substitution Request",
                    body=f"{applicant_name} requested you to substitute for Period {period_inst.period_no} on {sub_date.strftime('%d-%m-%Y')}.",
                    data={'type': 'substitution_request', 'substitution_id': str(sub_obj.id), 'leave_id': str(leave_app.id)}
                )
            except Exception:
                pass

        # If no substitutions were required, immediately notify Department HOD or Principal/VP
        if initial_status == 'PENDING_PRINCIPAL_APPROVAL':
            _notify_principals_for_approval(leave_app)
        elif initial_status == 'PENDING_APPROVAL':
            _notify_department_hods_for_approval(leave_app)

        serializer = self.get_serializer(leave_app)
        _broadcast_realtime(serializer.data, 'leave_created')

        return Response({
            "code": 201,
            "message": "Leave application submitted successfully.",
            "data": serializer.data
        }, status=status.HTTP_201_CREATED)

    def _get_policy_and_balances(self, user, acad_year, ref_date=None):
        """Compute CL, OD, and Permission quotas and usage for the active policy."""
        ref_date = ref_date or timezone.localdate()
        policy = LeavePolicy.objects.filter(academic_year=acad_year, is_active=True).first() if acad_year else None
        if not policy:
            policy = LeavePolicy.objects.filter(is_active=True).first()

        leaves_qs = FacultyLeave.objects.filter(
            applicant=user,
            status__in=['PENDING_SUBSTITUTION', 'PENDING_APPROVAL', 'PENDING_PRINCIPAL_APPROVAL', 'APPROVED']
        )
        if acad_year:
            leaves_qs = leaves_qs.filter(academic_year=acad_year)

        def _calc_quota(leave_types, limit_val, period, is_count=False, carry_forward=False):
            if not policy:
                return {"total": 0, "used": 0, "remaining": 0, "period": "YEARLY", "unlimited": False}

            if period == 'UNLIMITED':
                qs = leaves_qs.filter(leave_type__in=leave_types)
                used = qs.count() if is_count else sum(float(l.total_days) for l in qs)
                return {"total": None, "used": used, "remaining": None, "period": "UNLIMITED", "unlimited": True}

            if period == 'MONTHLY':
                if carry_forward and acad_year and getattr(acad_year, 'start_date', None):
                    start_d = acad_year.start_date
                    months_elapsed = max(1, (ref_date.year - start_d.year) * 12 + (ref_date.month - start_d.month) + 1)
                    total_allowed = float(limit_val) * months_elapsed
                    qs = leaves_qs.filter(leave_type__in=leave_types).filter(
                        Q(from_date__year__lt=ref_date.year) |
                        Q(from_date__year=ref_date.year, from_date__month__lte=ref_date.month)
                    )
                else:
                    total_allowed = int(limit_val) if is_count else float(limit_val)
                    qs = leaves_qs.filter(
                        leave_type__in=leave_types,
                        from_date__year=ref_date.year,
                        from_date__month=ref_date.month
                    )
            else:
                total_allowed = int(limit_val) if is_count else float(limit_val)
                qs = leaves_qs.filter(leave_type__in=leave_types)

            used = qs.count() if is_count else sum(float(l.total_days) for l in qs)
            remaining = max(0 if is_count else 0.0, total_allowed - used)
            return {
                "total": total_allowed,
                "used": used,
                "remaining": remaining,
                "period": period,
                "unlimited": False,
            }

        return {
            "cl": _calc_quota(
                ['FULL_DAY', 'HALF_DAY_FN', 'HALF_DAY_AN'],
                policy.total_cl if policy else 0,
                policy.cl_period if policy else 'YEARLY',
                is_count=False,
                carry_forward=bool(policy and policy.cl_carry_forward),
            ),
            "od": _calc_quota(
                ['OD'],
                policy.total_od if policy else 0,
                policy.od_period if policy else 'YEARLY',
                is_count=False,
            ),
            "permissions": _calc_quota(
                ['PERMISSION'],
                policy.total_permissions if policy else 0,
                policy.permission_period if policy else 'YEARLY',
                is_count=True,
            ),
        }

    @action(detail=False, methods=['get'], url_path='my-balance')
    def get_my_leave_balance(self, request):
        user = request.user
        acad_year = AcademicYear.objects.filter(is_display=True).first() or AcademicYear.objects.filter(is_active=True).first()
        balances = self._get_policy_and_balances(user, acad_year)

        return Response({
            "code": 200,
            "message": "Leave balance fetched successfully.",
            "data": balances
        }, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='approve')
    def approve_leave(self, request, pk=None):
        from common.push_service import send_push_notification
        leave_app = self.get_object()
        user = request.user
        role = getattr(user.role, 'role_name', '').upper() if hasattr(user, 'role') and user.role else ''
        is_principal_or_vp = ('PRINCIPAL' in role) or getattr(user, 'is_superuser', False) or role in ['ADMIN', 'ADMINISTRATOR', 'TECH_SUPPORTER', 'TS', 'ADMINISTRATION_OFFICER', 'ADMINISTRATIVE_OFFICER', 'AO']
        is_hod = (role == 'HOD') or (hasattr(user, 'hod_departments') and user.hod_departments.exists())

        if not is_principal_or_vp and not is_hod:
            return Response({"code": 403, "message": "Only HOD, Principal, or Admin can approve leaves."}, status=status.HTTP_403_FORBIDDEN)

        # Stage 1: If current status is PENDING_APPROVAL and approver is HOD
        # Forward to Principal & Vice Principal for final approval
        if leave_app.status == 'PENDING_APPROVAL' and is_hod and not is_principal_or_vp:
            leave_app.status = 'PENDING_PRINCIPAL_APPROVAL'
            leave_app.save(update_fields=['status', 'updated_at'])

            Notification.objects.filter(related_leave=leave_app, user=user).update(is_read=True)

            # Notify Principal and Vice Principal with push notifications
            _notify_principals_for_approval(leave_app, recommended_by=user)

            # Inform applicant that HOD has recommended and forwarded
            Notification.objects.create(
                user=leave_app.applicant,
                sender=user,
                title="Leave Application Recommended by HOD",
                message=(
                    f"Your leave application from {leave_app.from_date.strftime('%d-%m-%Y')} "
                    f"to {leave_app.to_date.strftime('%d-%m-%Y')} has been approved by your HOD "
                    f"and forwarded to Principal & Vice Principal for final approval."
                ),
                notification_type='LEAVE_STATUS',
                related_leave=leave_app,
                created_by=user,
                updated_by=user
            )

            try:
                send_push_notification(
                    user=leave_app.applicant,
                    title="Leave Recommended by HOD",
                    body=f"Your leave from {leave_app.from_date.strftime('%d-%m-%Y')} to {leave_app.to_date.strftime('%d-%m-%Y')} was recommended by HOD and sent to Principal.",
                    data={'type': 'leave_status', 'leave_id': str(leave_app.id), 'status': 'PENDING_PRINCIPAL_APPROVAL'}
                )
            except Exception:
                pass

            _broadcast_realtime({'leave_id': leave_app.id}, 'leave_updated')
            serializer = self.get_serializer(leave_app)
            return Response({
                "code": 200,
                "message": "Leave application approved by HOD and forwarded to Principal & Vice Principal for final approval.",
                "data": serializer.data
            }, status=status.HTTP_200_OK)

        # Stage 2: Final approval by Principal, Vice Principal, Admin, or Superuser
        leave_app.status = 'APPROVED'
        leave_app.approved_by = user
        leave_app.save(update_fields=['status', 'approved_by', 'updated_at'])

        approver_title = "Principal / Vice Principal" if is_principal_or_vp else "HOD"

        # Notify applicant of final approval
        Notification.objects.create(
            user=leave_app.applicant,
            sender=user,
            title="Leave Application Approved",
            message=f"Your leave application from {leave_app.from_date.strftime('%d-%m-%Y')} to {leave_app.to_date.strftime('%d-%m-%Y')} has been granted final approval by {approver_title} ({user.name or user.username}).",
            notification_type='LEAVE_STATUS',
            related_leave=leave_app,
            created_by=user,
            updated_by=user
        )

        try:
            send_push_notification(
                user=leave_app.applicant,
                title="Leave Application Approved",
                body=f"Your leave application from {leave_app.from_date.strftime('%d-%m-%Y')} to {leave_app.to_date.strftime('%d-%m-%Y')} has been approved by {approver_title}.",
                data={'type': 'leave_status', 'leave_id': str(leave_app.id), 'status': 'APPROVED'}
            )
        except Exception:
            pass

        Notification.objects.filter(related_leave=leave_app, user=user).update(is_read=True)
        _broadcast_realtime({'leave_id': leave_app.id}, 'leave_updated')

        serializer = self.get_serializer(leave_app)
        return Response({"code": 200, "message": "Leave application approved successfully.", "data": serializer.data}, status=status.HTTP_200_OK)

    @action(detail=True, methods=['post'], url_path='reject')
    def reject_leave(self, request, pk=None):
        from common.push_service import send_push_notification
        leave_app = self.get_object()
        user = request.user
        role = getattr(user.role, 'role_name', '').upper() if hasattr(user, 'role') and user.role else ''
        is_principal_or_vp = ('PRINCIPAL' in role) or getattr(user, 'is_superuser', False) or role in ['ADMIN', 'ADMINISTRATOR', 'TECH_SUPPORTER', 'TS', 'ADMINISTRATION_OFFICER', 'ADMINISTRATIVE_OFFICER', 'AO']
        is_hod = (role == 'HOD') or (hasattr(user, 'hod_departments') and user.hod_departments.exists())

        if not is_principal_or_vp and not is_hod:
            return Response({"code": 403, "message": "Only HOD, Principal, or Admin can reject leaves."}, status=status.HTTP_403_FORBIDDEN)

        reason = request.data.get('rejection_reason', '').strip()

        leave_app.status = 'REJECTED'
        leave_app.rejection_reason = reason
        leave_app.approved_by = user
        leave_app.save(update_fields=['status', 'rejection_reason', 'approved_by', 'updated_at'])

        approver_title = "Principal / Vice Principal" if is_principal_or_vp else "HOD"

        Notification.objects.create(
            user=leave_app.applicant,
            sender=user,
            title="Leave Application Rejected",
            message=f"Your leave application from {leave_app.from_date.strftime('%d-%m-%Y')} to {leave_app.to_date.strftime('%d-%m-%Y')} was rejected by {approver_title} ({user.name or user.username}). Reason: {reason or 'N/A'}",
            notification_type='LEAVE_STATUS',
            related_leave=leave_app,
            created_by=user,
            updated_by=user
        )

        try:
            send_push_notification(
                user=leave_app.applicant,
                title="Leave Application Rejected",
                body=f"Your leave application from {leave_app.from_date.strftime('%d-%m-%Y')} to {leave_app.to_date.strftime('%d-%m-%Y')} was rejected by {approver_title}.",
                data={'type': 'leave_status', 'leave_id': str(leave_app.id), 'status': 'REJECTED'}
            )
        except Exception:
            pass

        Notification.objects.filter(related_leave=leave_app, user=user).update(is_read=True)
        _broadcast_realtime({'leave_id': leave_app.id}, 'leave_updated')

        serializer = self.get_serializer(leave_app)
        return Response({"code": 200, "message": "Leave application rejected.", "data": serializer.data}, status=status.HTTP_200_OK)


class ClassSubstitutionViewSet(AdminWriteMixin, viewsets.ModelViewSet):
    queryset = ClassSubstitution.objects.all().order_by('-id')
    serializer_class = ClassSubstitutionSerializer
    permission_classes = [ClassSubstitutionPermission]
    model_label = "Class Substitution"

    def get_queryset(self):

        user = self.request.user
        if not user or not user.is_authenticated:
            return ClassSubstitution.objects.none()
        if getattr(user, 'is_superuser', False) or getattr(user, 'is_staff', False) or (getattr(user, 'role', None) and user.role.role_name.upper() in ['ADMIN', 'ADMINISTRATOR', 'PRINCIPAL', 'VICE_PRINCIPAL', 'HOD']):
            return ClassSubstitution.objects.all().order_by('-id')
        return ClassSubstitution.objects.filter(
            Q(substitute_faculty=user) | Q(original_faculty=user)
        ).order_by('-id')

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        return Response({"code": 200, "message": "Substitutions listed successfully", "data": response.data}, status=status.HTTP_200_OK)



    @action(detail=True, methods=['post'], url_path='respond')
    @transaction.atomic
    def respond_substitution(self, request, pk=None):
        sub_obj = self.get_object()
        user = request.user
        action_type = request.data.get('action', '').upper()
        rejection_reason = request.data.get('rejection_reason', '').strip()

        if sub_obj.substitute_faculty != user and not getattr(user, 'is_superuser', False):
            return Response({"code": 403, "message": "You are not authorized to respond to this substitution request."}, status=status.HTTP_403_FORBIDDEN)


        if action_type not in ['ACCEPT', 'REJECT']:
            return Response({"code": 400, "message": "Invalid action. Choose ACCEPT or REJECT."}, status=status.HTTP_400_BAD_REQUEST)

        orig_fac = sub_obj.original_faculty
        sub_fac_name = user.name or user.username


        if action_type == 'ACCEPT':
            sub_obj.status = 'ACCEPTED'
            sub_obj.save(update_fields=['status', 'updated_at'])

            # Send Notification to Original Faculty
            Notification.objects.create(
                user=orig_fac,
                sender=user,
                title="Substitution Accepted",
                message=f"{sub_fac_name} accepted your substitution request for P{sub_obj.period.period_no} on {sub_obj.date.strftime('%d-%m-%Y')}.",
                notification_type='SUBSTITUTION_RESPONSE',
                related_substitution=sub_obj,
                related_leave=sub_obj.leave_application,
                created_by=user,
                updated_by=user
            )

            # Mark associated substitution request notification as read
            Notification.objects.filter(related_substitution=sub_obj, user=user).update(is_read=True)

            # Check if all substitutions for the leave application are accepted
            leave_app = sub_obj.leave_application
            all_subs = leave_app.substitutions.all()
            if all_subs.exists() and all(s.status == 'ACCEPTED' for s in all_subs):
                applicant_name = leave_app.applicant.name or leave_app.applicant.username
                sub_lines = []
                for s in all_subs:
                    p_num = s.period.period_no if s.period else 'N/A'
                    sub_fac_name = s.substitute_faculty.name or s.substitute_faculty.username
                    sec_name = s.section.sections if s.section else 'N/A'
                    dept_code = (s.department.short_name or s.department.department_code) if s.department else ''
                    sub_lines.append(f"Period {p_num}: Transferred to {sub_fac_name} ({dept_code} Sec {sec_name})")

                sub_summary = "\n".join(sub_lines)

                is_applicant_hod = (
                    getattr(leave_app.applicant.role, 'role_name', '').upper() == 'HOD' or
                    (hasattr(leave_app.applicant, 'hod_departments') and leave_app.applicant.hod_departments.exists())
                )

                if is_applicant_hod:
                    leave_app.status = 'PENDING_PRINCIPAL_APPROVAL'
                    leave_app.save(update_fields=['status', 'updated_at'])
                    _notify_principals_for_approval(leave_app, sub_summary=sub_summary)
                else:
                    leave_app.status = 'PENDING_APPROVAL'
                    leave_app.save(update_fields=['status', 'updated_at'])
                    _notify_department_hods_for_approval(leave_app, sub_summary=sub_summary)

            _broadcast_realtime({'substitution_id': sub_obj.id}, 'substitution_accepted')
            return Response({"code": 200, "message": "Substitution request accepted successfully.", "data": self.get_serializer(sub_obj).data}, status=status.HTTP_200_OK)

        else: # REJECT
            from common.push_service import send_push_notification
            sub_obj.status = 'REJECTED'
            sub_obj.rejection_reason = rejection_reason
            sub_obj.save(update_fields=['status', 'rejection_reason', 'updated_at'])

            Notification.objects.create(
                user=orig_fac,
                sender=user,
                title="Substitution Rejected",
                message=f"{sub_fac_name} rejected your substitution request for P{sub_obj.period.period_no} on {sub_obj.date.strftime('%d-%m-%Y')}. Reason: {rejection_reason or 'N/A'}",
                notification_type='SUBSTITUTION_RESPONSE',
                related_substitution=sub_obj,
                related_leave=sub_obj.leave_application,
                created_by=user,
                updated_by=user
            )

            try:
                send_push_notification(
                    user=orig_fac,
                    title="Substitution Request Rejected",
                    body=f"{sub_fac_name} rejected substitution for Period {sub_obj.period.period_no} on {sub_obj.date.strftime('%d-%m-%Y')}.",
                    data={'type': 'substitution_rejected', 'substitution_id': str(sub_obj.id), 'leave_id': str(sub_obj.leave_application.id)}
                )
            except Exception:
                pass

            Notification.objects.filter(related_substitution=sub_obj, user=user).update(is_read=True)

            _broadcast_realtime({'substitution_id': sub_obj.id}, 'substitution_rejected')
            return Response({"code": 200, "message": "Substitution request rejected.", "data": self.get_serializer(sub_obj).data}, status=status.HTTP_200_OK)


    @action(detail=True, methods=['post'], url_path='reassign')
    @transaction.atomic
    def reassign_substitute(self, request, pk=None):
        sub_obj = self.get_object()
        user = request.user
        new_substitute_id = request.data.get('substitute_faculty_id')

        if sub_obj.original_faculty != user and not getattr(user, 'is_superuser', False):
            return Response({"code": 403, "message": "Only the requesting faculty can reassign this substitution."}, status=status.HTTP_403_FORBIDDEN)


        try:
            new_sub_fac = User.objects.get(id=new_substitute_id)
        except User.DoesNotExist:
            return Response({"code": 404, "message": "Selected substitute faculty not found."}, status=status.HTTP_404_NOT_FOUND)

        sub_obj.substitute_faculty = new_sub_fac
        sub_obj.status = 'PENDING'
        sub_obj.rejection_reason = None
        sub_obj.save(update_fields=['substitute_faculty', 'status', 'rejection_reason', 'updated_at'])

        applicant_name = user.name or user.username

        p_time = f"{sub_obj.period.start_time.strftime('%I:%M %p')}"
        notif_msg = (
            f"{applicant_name} has requested you to substitute for Period {sub_obj.period.period_no} ({p_time}) "
            f"on {sub_obj.date.strftime('%d-%m-%Y')} for {sub_obj.department.short_name or sub_obj.department.department_code} (Sec {sub_obj.section.sections})."
        )

        Notification.objects.create(
            user=new_sub_fac,
            sender=user,
            title="Class Substitution Request",
            message=notif_msg,
            notification_type='SUBSTITUTION_REQUEST',
            related_substitution=sub_obj,
            related_leave=sub_obj.leave_application,
            created_by=user,
            updated_by=user
        )

        _broadcast_realtime({'substitution_id': sub_obj.id}, 'notification_received', target_user_id=new_sub_fac.id)
        return Response({"code": 200, "message": "Substitution reassigned successfully.", "data": self.get_serializer(sub_obj).data}, status=status.HTTP_200_OK)


class NotificationViewSet(viewsets.ModelViewSet):
    queryset = Notification.objects.select_related(
        'sender', 'related_substitution', 'related_substitution__period',
        'related_substitution__day', 'related_substitution__original_faculty',
        'related_substitution__substitute_faculty', 'related_substitution__department',
        'related_substitution__batch', 'related_substitution__section',
        'related_substitution__subject', 'related_leave', 'related_leave__applicant',
        'related_leave__department', 'related_hostel_leave', 'related_hostel_leave__student',
        'related_hostel_leave__student__department', 'related_hostel_leave__student__application', 'related_hostel_leave__student__application__candidate'
    ).all().order_by('-created_at')
    serializer_class = NotificationSerializer
    permission_classes = [NotificationPermission]

    def get_queryset(self):
        user = self.request.user
        if not user or not user.is_authenticated:
            return Notification.objects.none()

        # Ensure missing notifications are synced on the fly for pending hostel leaves
        try:
            role_name = getattr(getattr(user, 'role', None), 'role_name', '').upper()
            if 'HOD' in role_name:
                dept_ids = []
                if hasattr(user, 'user_details') and user.user_details.exists():
                    for ud in user.user_details.all():
                        if ud.department_id:
                            dept_ids.append(ud.department_id)

                pending_hod_reqs = HostelLeaveRequest.objects.filter(status='PENDING_HOD')
                if dept_ids:
                    pending_hod_reqs = pending_hod_reqs.filter(student__department_id__in=dept_ids)

                for req in pending_hod_reqs:
                    if not Notification.objects.filter(user=user, related_hostel_leave=req).exists():
                        student_name = getattr(req.student.user, 'name', '') if getattr(req.student, 'user', None) else f"Student #{req.student.id}"
                        dept_code = getattr(req.student.department, 'department_code', '') if getattr(req.student, 'department', None) else ''
                        roll_info = f" ({req.student.roll_number})" if getattr(req.student, 'roll_number', None) else ""
                        Notification.objects.create(
                            user=user,
                            sender=req.created_by,
                            title=f"Hostel Leave Approval Required: {student_name}",
                            message=f"Student {student_name}{roll_info} from department {dept_code} has submitted a hostel leave request from {req.from_date} to {req.to_date}.\nHostel Warden has approved it. Please review and give HOD approval.",
                            notification_type='HOSTEL_LEAVE',
                            related_hostel_leave=req,
                            created_by=req.created_by,
                            updated_by=req.updated_by
                        )
            elif any(k in role_name for k in ['WARDEN', 'HOSTEL']):
                pending_warden_reqs = HostelLeaveRequest.objects.filter(status='PENDING_HOSTEL')
                for req in pending_warden_reqs:
                    if not Notification.objects.filter(user=user, related_hostel_leave=req).exists():
                        student_name = getattr(req.student.user, 'name', '') if getattr(req.student, 'user', None) else f"Student #{req.student.id}"
                        dept_code = getattr(req.student.department, 'department_code', '') if getattr(req.student, 'department', None) else ''
                        roll_info = f" ({req.student.roll_number})" if getattr(req.student, 'roll_number', None) else ""
                        Notification.objects.create(
                            user=user,
                            sender=req.created_by,
                            title=f"Hostel Leave Application Received: {student_name}",
                            message=f"Student {student_name}{roll_info} from department {dept_code} has submitted a hostel leave request from {req.from_date} to {req.to_date}.",
                            notification_type='HOSTEL_LEAVE',
                            related_hostel_leave=req,
                            created_by=req.created_by,
                            updated_by=req.updated_by
                        )
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"[Notification Sync Error] {e}")

        return super().get_queryset().filter(user=user)

    def list(self, request, *args, **kwargs):
        response = super().list(request, *args, **kwargs)
        return Response({"code": 200, "message": "Notifications listed successfully", "data": response.data}, status=status.HTTP_200_OK)



    @action(detail=False, methods=['post'], url_path='mark-read')
    def mark_read(self, request):
        notification_ids = request.data.get('notification_ids', [])
        user = request.user
        if notification_ids:
            Notification.objects.filter(user=user, id__in=notification_ids).update(is_read=True)
        else:
            Notification.objects.filter(user=user).update(is_read=True)
        return Response({"code": 200, "message": "Notifications marked as read."}, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'], url_path='unread-count')
    def unread_count(self, request):
        user = request.user
        if not user or not user.is_authenticated:
            return Response({"code": 200, "unread_count": 0}, status=status.HTTP_200_OK)
        cnt = Notification.objects.filter(user=user, is_read=False).count()
        return Response({"code": 200, "unread_count": cnt}, status=status.HTTP_200_OK)


# ─── Custom Helper APIs ───────────────────────────────────────────────────────

class LeaveHelperViewSet(viewsets.ViewSet):
    permission_classes = [IsAuthenticated]

    @action(detail=False, methods=['get'], url_path='affected-slots')
    def get_affected_slots(self, request):
        """Fetches class timetable slots taught by logged-in faculty between from_date and to_date."""
        user = request.user
        from_date_str = request.query_params.get('from_date')
        to_date_str = request.query_params.get('to_date')
        leave_type = request.query_params.get('leave_type', 'FULL_DAY')
        from_time_str = request.query_params.get('from_time')
        to_time_str = request.query_params.get('to_time')

        if not from_date_str or not to_date_str:
            return Response({"code": 400, "message": "from_date and to_date query parameters are required."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            d_from = datetime.strptime(from_date_str, '%Y-%m-%d').date()
            d_to = datetime.strptime(to_date_str, '%Y-%m-%d').date()
        except ValueError:
            return Response({"code": 400, "message": "Invalid date format. Use YYYY-MM-DD."}, status=status.HTTP_400_BAD_REQUEST)

        t_from = None
        t_to = None
        if leave_type == 'PERMISSION' and from_time_str and to_time_str:
            for fmt in ('%H:%M', '%H:%M:%S'):
                try:
                    if t_from is None:
                        t_from = datetime.strptime(str(from_time_str).strip(), fmt).time()
                except ValueError:
                    pass
                try:
                    if t_to is None:
                        t_to = datetime.strptime(str(to_time_str).strip(), fmt).time()
                except ValueError:
                    pass

        slots_data = []
        curr_date = d_from
        while curr_date <= d_to:
            # Determine effective Day Order for curr_date
            cal_evt = AcademicCalendarEvent.objects.filter(date=curr_date).first()
            if cal_evt and cal_evt.event_type in ['HOLIDAY', 'SUSPENSION'] and cal_evt.session_scope == 'FULL_DAY':
                curr_date += timedelta(days=1)
                continue

            day_code = curr_date.strftime('%A').upper()[:3]
            if cal_evt and cal_evt.event_type in ['DAY_ORDER', 'DAY_ORDER_SWAP'] and cal_evt.target_day:
                day_code = cal_evt.target_day.day_code.upper()[:3]

            try:
                day_inst = Day.objects.get(day_code__iexact=day_code)
            except Day.DoesNotExist:
                curr_date += timedelta(days=1)
                continue

            # Query ClassTimetables taught by this faculty on this day
            timetables = ClassTimetable.objects.filter(
                faculty=user,
                day=day_inst
            ).select_related('period', 'department', 'batch', 'semester', 'section', 'subject').order_by('period__period_no')

            for tt in timetables:
                # If Half Day FN, only include forenoon periods (1 to 4)
                if leave_type == 'HALF_DAY_FN' and tt.period.period_no > 4:
                    continue
                # If Half Day AN, only include afternoon periods (5+)
                if leave_type == 'HALF_DAY_AN' and tt.period.period_no <= 4:
                    continue
                # If Hourly Permission, only include periods overlapping [from_time, to_time)
                if leave_type == 'PERMISSION' and t_from and t_to:
                    if not (tt.period.start_time < t_to and tt.period.end_time > t_from):
                        continue

                p_time = f"{tt.period.start_time.strftime('%I:%M %p')} - {tt.period.end_time.strftime('%I:%M %p')}"
                slots_data.append({
                    'date': curr_date.strftime('%Y-%m-%d'),
                    'day_id': day_inst.id,
                    'day_code': day_code,
                    'period_id': tt.period.id,
                    'period_no': tt.period.period_no,
                    'period_time': p_time,
                    'department_id': tt.department.id,
                    'department_code': tt.department.department_code,
                    'department_short_name': tt.department.short_name or tt.department.department_code,
                    'batch_id': tt.batch.id,
                    'batch_name': tt.batch.batch,
                    'semester_id': tt.semester.id,
                    'section_id': tt.section.id,
                    'section_name': tt.section.sections,
                    'subject_id': tt.subject.id if tt.subject else None,
                    'subject_code': tt.subject.subject_code if tt.subject else '',
                    'subject_name': tt.subject.subject_name if tt.subject else 'Activity',
                    'class_timetable_id': tt.id
                })

            curr_date += timedelta(days=1)

        return Response({"code": 200, "message": "Affected slots fetched successfully.", "data": slots_data}, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'], url_path='available-substitutes')
    def get_available_substitutes(self, request):
        """Lists free faculty members from the SAME department (+ HOD) for a given date, period, and department."""
        user = request.user
        date_str = request.query_params.get('date')
        period_id = request.query_params.get('period_id')
        department_id = request.query_params.get('department_id')

        if not date_str or not period_id or not department_id:
            return Response({"code": 400, "message": "date, period_id, and department_id are required."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            target_date = datetime.strptime(date_str, '%Y-%m-%d').date()
            period_inst = Period.objects.get(id=period_id)
            dept_inst = Department.objects.get(id=department_id)
        except (ValueError, Period.DoesNotExist, Department.DoesNotExist):
            return Response({"code": 400, "message": "Invalid date, period, or department."}, status=status.HTTP_400_BAD_REQUEST)

        # Resolve day order code for target_date
        cal_evt = AcademicCalendarEvent.objects.filter(date=target_date).first()
        day_code = target_date.strftime('%A').upper()[:3]
        if cal_evt and cal_evt.event_type in ['DAY_ORDER', 'DAY_ORDER_SWAP'] and cal_evt.target_day:
            day_code = cal_evt.target_day.day_code.upper()[:3]

        day_inst = Day.objects.filter(day_code__iexact=day_code).first()

        # Find all faculty/HOD in this department
        dept_faculties = User.objects.filter(
            status='ACTIVE'
        ).filter(
            Q(user_details__department=dept_inst) |
            Q(hod_departments=dept_inst) |
            Q(class_timetables__department=dept_inst)
        ).exclude(id=user.id).distinct()



        # Fallback: if department has no specific assigned users in user_details, get all active FACULTY and HOD users
        if not dept_faculties.exists():
            dept_faculties = User.objects.filter(
                status='ACTIVE',
                role__role_name__in=['FACULTY', 'HOD', 'Faculty', 'Hod']
            ).exclude(id=user.id).distinct()


        # Faculties busy teaching in ClassTimetable during this period
        busy_faculty_ids = []
        if day_inst:
            busy_faculty_ids = list(ClassTimetable.objects.filter(
                day=day_inst,
                period=period_inst
            ).values_list('faculty_id', flat=True))

        # Faculties busy taking an accepted or pending substitution during this period
        busy_substitute_ids = list(ClassSubstitution.objects.filter(
            date=target_date,
            period=period_inst,
            status__in=['PENDING', 'ACCEPTED']
        ).values_list('substitute_faculty_id', flat=True))

        all_busy_ids = set(busy_faculty_ids + busy_substitute_ids)

        available_list = []
        for fac in dept_faculties:
            if fac.id in all_busy_ids:
                continue

            full_name = fac.name or fac.username
            is_hod = fac.hod_departments.filter(id=dept_inst.id).exists()

            available_list.append({
                'id': fac.id,
                'username': fac.username,
                'name': full_name,
                'is_hod': is_hod
            })

        return Response({"code": 200, "message": "Available substitutes fetched.", "data": available_list}, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'], url_path='my-substitute-slots')
    def get_my_substitute_slots(self, request):
        """Returns accepted substitution slots for logged-in faculty for Attendance Entry."""
        user = request.user
        date_str = request.query_params.get('date')

        if not date_str:
            return Response({"code": 400, "message": "date parameter is required."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            target_date = datetime.strptime(date_str, '%Y-%m-%d').date()
        except ValueError:
            return Response({"code": 400, "message": "Invalid date format. Use YYYY-MM-DD."}, status=status.HTTP_400_BAD_REQUEST)

        subs = ClassSubstitution.objects.filter(
            substitute_faculty=user,
            date=target_date,
            status='ACCEPTED'
        ).select_related('period', 'department', 'batch', 'semester', 'section', 'subject', 'original_faculty')

        results = []
        for s in subs:
            p_time = f"{s.period.start_time.strftime('%I:%M %p')} - {s.period.end_time.strftime('%I:%M %p')}"
            orig_name = s.original_faculty.name or s.original_faculty.username

            results.append({
                'id': s.id,
                'class_timetable_id': s.class_timetable_id,
                'date': s.date.strftime('%Y-%m-%d'),
                'period_id': s.period.id,
                'period_no': s.period.period_no,
                'period_time': p_time,
                'department_id': s.department.id,
                'department_code': s.department.department_code,
                'department_short_name': s.department.short_name or s.department.department_code,
                'batch_id': s.batch.id,
                'batch_name': s.batch.batch,
                'semester_id': s.semester.id,
                'section_id': s.section.id,
                'section_name': s.section.sections,
                'subject_id': s.subject.id if s.subject else None,
                'subject_code': s.subject.subject_code if s.subject else '',
                'subject_name': s.subject.subject_name if s.subject else 'Activity',
                'original_faculty_name': orig_name
            })

        return Response({"code": 200, "message": "Substitute slots fetched.", "data": results}, status=status.HTTP_200_OK)


class HostelLeaveRequestViewSet(AdminWriteMixin, viewsets.ModelViewSet):
    queryset = HostelLeaveRequest.objects.select_related(
        'student', 'student__department', 'student__section', 'student__batch', 'student__application', 'student__application__candidate',
        'hostel_approved_by', 'hod_approved_by',
        'created_by', 'created_by__role', 'updated_by', 'updated_by__role'
    ).all().order_by('-id')
    serializer_class = HostelLeaveRequestSerializer
    permission_classes = [IsAuthenticated]
    model_label = 'Hostel Leave Request'

    def _broadcast_change(self, instance, event_name):
        try:
            from asgiref.sync import async_to_sync
            from channels.layers import get_channel_layer
            channel_layer = get_channel_layer()
            if channel_layer:
                async_to_sync(channel_layer.group_send)(
                    'realtime_updates',
                    {
                        'type': 'broadcast_update',
                        'data': {
                            'event': event_name,
                            'model': 'HostelLeaveRequest',
                            'payload': HostelLeaveRequestSerializer(instance).data
                        }
                    }
                )
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"[WebSocket Broadcast Error] {e}")

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        role = getattr(getattr(user, 'role', None), 'role_name', '').upper()

        if role == 'STUDENT' or hasattr(user, 'student'):
            from student.models import Student
            try:
                student = Student.objects.filter(application__candidate__name=user.name).first() or getattr(user, 'student', None)
                if student:
                    qs = qs.filter(student=student)
            except Exception:
                pass

        # HOD Role Isolation: filter student hostel leave requests by HOD's department from user_details / hod_departments
        if role == 'HOD':
            dept_ids = []
            if hasattr(user, 'hod_departments') and user.hod_departments.exists():
                dept_ids.extend(list(user.hod_departments.values_list('id', flat=True)))
            if hasattr(user, 'user_details') and user.user_details.exists():
                for ud in user.user_details.all():
                    if ud.department and ud.department.id not in dept_ids:
                        dept_ids.append(ud.department.id)
            if dept_ids:
                qs = qs.filter(student__department_id__in=dept_ids)
            else:
                qs = qs.none()

        status_param = self.request.query_params.get('status')
        dept_param = self.request.query_params.get('department_id')
        student_id_param = self.request.query_params.get('student_id')
        search_param = self.request.query_params.get('search')
        from_date_param = self.request.query_params.get('from_date')
        to_date_param = self.request.query_params.get('to_date')

        if status_param:
            qs = qs.filter(status=status_param)
        if dept_param:
            qs = qs.filter(student__department_id=dept_param)
        if student_id_param:
            qs = qs.filter(student_id=student_id_param)
        if from_date_param:
            qs = qs.filter(from_date__gte=from_date_param)
        if to_date_param:
            qs = qs.filter(to_date__lte=to_date_param)
        if search_param:
            qs = qs.filter(
                Q(student__roll_number__icontains=search_param) |
                Q(student__register_number__icontains=search_param) |
                Q(student__application__candidate__name__icontains=search_param) |
                Q(reason__icontains=search_param)
            )

        return qs

    def perform_create(self, serializer):
        user = self.request.user
        from student.models import Student
        from rest_framework.exceptions import ValidationError
        
        student_id = self.request.data.get('student_id') or self.request.data.get('student')
        student = None
        if student_id:
            try:
                student = Student.objects.select_related('application', 'application__candidate').filter(id=student_id).first()
            except Exception:
                pass
        if not student and hasattr(user, 'student'):
            student = user.student
        if not student:
            student = Student.objects.select_related('application', 'application__candidate').filter(application__candidate=user).first()
            if not student and getattr(user, 'name', None):
                student = Student.objects.select_related('application', 'application__candidate').filter(application__candidate__name=user.name).first()

        if not student:
            # Fallback: grab first hostler student for dev testing if user is admin testing
            student = Student.objects.filter(is_hostler=True).first()

        if not student:
            raise ValidationError({"student": "Student ID is required to apply for hostel leave."})

        # CRITICAL VERIFICATION: Check that student is verified as a Hostler
        if not student.is_hostler:
            student_name = getattr(student.user, 'name', '') if getattr(student, 'user', None) else f"Student #{student.id}"
            raise ValidationError({
                "student": f"Student '{student_name}' is marked as a Day Scholar (not a Hostler). Only verified Hostler students can apply for hostel leave."
            })


        from_date = serializer.validated_data.get('from_date')
        to_date = serializer.validated_data.get('to_date')
        total_days = 1.0
        if from_date and to_date:
            diff = (to_date - from_date).days + 1
            total_days = max(1.0, float(diff))

        instance = serializer.save(
            student=student,
            total_days=total_days,
            status='PENDING_HOSTEL',
            created_by=user,
            updated_by=user
        )

        # Send inbox Notification to Hostel Warden(s) and Admins
        try:
            wardens = User.objects.filter(
                Q(role__role_name__icontains='WARDEN') |
                Q(role__role_name__icontains='HOSTEL') |
                Q(role__role_name__iexact='ADMIN') |
                Q(role__role_name__iexact='ADMINISTRATOR')
            ).distinct()

            student_name = getattr(student.user, 'name', '') if getattr(student, 'user', None) else f"Student #{student.id}"
            roll_info = f" ({student.roll_number})" if getattr(student, 'roll_number', None) else ""
            dept_code = getattr(student.department, 'department_code', '') if getattr(student, 'department', None) else ''

            for warden in wardens:
                Notification.objects.create(
                    user=warden,
                    sender=user,
                    title=f"Hostel Leave Application Received: {student_name}",
                    message=f"Student {student_name}{roll_info} from {dept_code} has submitted a hostel leave request for {from_date} to {to_date}. Reason: {instance.reason}",
                    notification_type='HOSTEL_LEAVE',
                    related_hostel_leave=instance,
                    created_by=user,
                    updated_by=user
                )
                _broadcast_realtime({'hostel_leave_id': instance.id}, 'notification_received', target_user_id=warden.id)
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"[Hostel Leave Notification Error] {e}")

        self._broadcast_change(instance, 'hostel_leave_created')

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            return self.get_paginated_response(serializer.data)
        serializer = self.get_serializer(queryset, many=True)
        return Response({"code": 200, "message": "Hostel leave requests retrieved.", "data": serializer.data})

    def create(self, request, *args, **kwargs):
        response = super().create(request, *args, **kwargs)
        return Response({
            "code": 201,
            "message": "Hostel leave request submitted successfully to Hostel Dashboard.",
            "data": response.data
        }, status=status.HTTP_201_CREATED)

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        serializer = self.get_serializer(instance)
        return Response({"code": 200, "message": "Hostel leave request retrieved.", "data": serializer.data})

    @action(detail=True, methods=['post'], url_path='hostel-approve')
    def hostel_approve(self, request, pk=None):
        """Hostel Warden approves student leave request -> moves to PENDING_HOD."""
        user = request.user
        role_name = getattr(getattr(user, 'role', None), 'role_name', '').upper()

        if role_name in ['ADMIN', 'ADMINISTRATOR'] and not getattr(user, 'is_superuser', False):
            return Response({
                "code": 403,
                "message": "Administrator account has view-only access to Hostel Leave Requests. Only Hostel Wardens can give Hostel Approval."
            }, status=status.HTTP_403_FORBIDDEN)

        instance = self.get_object()
        if instance.status != 'PENDING_HOSTEL':
            return Response({
                "code": 400,
                "message": f"Cannot approve request with current status '{instance.get_status_display()}'."
            }, status=status.HTTP_400_BAD_REQUEST)

        remarks = request.data.get('hostel_remarks', '') or request.data.get('remarks', '')
        instance.status = 'PENDING_HOD'
        instance.hostel_approved_by = user
        instance.hostel_approved_at = datetime.now()
        instance.hostel_remarks = remarks
        instance.updated_by = user
        instance.save()

        try:
            student_user = getattr(instance.student, 'user', None)
            if student_user:
                Notification.objects.create(
                    user=student_user,
                    sender=user,
                    title="Hostel Leave Approved by Hostel Warden",
                    message=f"Your leave request for {instance.from_date} to {instance.to_date} has been approved by Hostel Warden and forwarded to Department HOD.",
                    notification_type='HOSTEL_LEAVE',
                    related_hostel_leave=instance
                )
                _broadcast_realtime({'hostel_leave_id': instance.id}, 'notification_received', target_user_id=student_user.id)

            # Find HOD(s) to notify in their inbox
            hod_qs = User.objects.filter(
                Q(role__role_name__iexact='HOD') |
                Q(role__role_name__icontains='HOD')
            ).distinct()

            student_name = getattr(instance.student.user, 'name', '') if getattr(instance.student, 'user', None) else f"Student #{instance.student.id}"
            dept_code = getattr(instance.student.department, 'department_code', '') if getattr(instance.student, 'department', None) else ''
            roll_info = f" ({instance.student.roll_number})" if getattr(instance.student, 'roll_number', None) else ""

            for hod in hod_qs:
                Notification.objects.create(
                    user=hod,
                    sender=user,
                    title=f"Hostel Leave Approval Required: {student_name}",
                    message=f"Student {student_name}{roll_info} from department {dept_code} has submitted a hostel leave request from {instance.from_date} to {instance.to_date}.\nHostel Warden has approved it. Please review and give HOD approval.",
                    notification_type='HOSTEL_LEAVE',
                    related_hostel_leave=instance,
                    created_by=user,
                    updated_by=user
                )
                _broadcast_realtime({'hostel_leave_id': instance.id}, 'notification_received', target_user_id=hod.id)
        except Exception as e:
            import logging
            logging.getLogger(__name__).error(f"[HOD Notification Error on Warden Approval] {e}")

        self._broadcast_change(instance, 'hostel_leave_updated')

        serializer = self.get_serializer(instance)
        return Response({
            "code": 200,
            "message": "Hostel leave approved by Hostel Warden and forwarded to Department HOD.",
            "data": serializer.data
        })

    @action(detail=True, methods=['post'], url_path='hostel-reject')
    def hostel_reject(self, request, pk=None):
        """Hostel Warden rejects student leave request."""
        user = request.user
        role_name = getattr(getattr(user, 'role', None), 'role_name', '').upper()

        if role_name in ['ADMIN', 'ADMINISTRATOR'] and not getattr(user, 'is_superuser', False):
            return Response({
                "code": 403,
                "message": "Administrator account has view-only access to Hostel Leave Requests."
            }, status=status.HTTP_403_FORBIDDEN)

        instance = self.get_object()
        if instance.status not in ['PENDING_HOSTEL', 'PENDING_HOD']:
            return Response({
                "code": 400,
                "message": f"Cannot reject request with status '{instance.get_status_display()}'."
            }, status=status.HTTP_400_BAD_REQUEST)

        rejection_reason = request.data.get('rejection_reason', '') or request.data.get('remarks', '')
        if not rejection_reason:
            return Response({
                "code": 400,
                "message": "Rejection reason is required."
            }, status=status.HTTP_400_BAD_REQUEST)

        instance.status = 'REJECTED_HOSTEL'
        instance.hostel_approved_by = user
        instance.hostel_approved_at = datetime.now()
        instance.hostel_remarks = rejection_reason
        instance.rejection_reason = rejection_reason
        instance.updated_by = user
        instance.save()

        try:
            student_user = getattr(instance.student, 'user', None)
            if student_user:
                Notification.objects.create(
                    user=student_user,
                    sender=user,
                    title="Hostel Leave Rejected",
                    message=f"Your leave request for {instance.from_date} to {instance.to_date} was rejected by Hostel Warden. Reason: {rejection_reason}",
                    notification_type='HOSTEL_LEAVE',
                    related_hostel_leave=instance
                )
        except Exception:
            pass

        self._broadcast_change(instance, 'hostel_leave_updated')

        serializer = self.get_serializer(instance)
        return Response({
            "code": 200,
            "message": "Hostel leave request rejected.",
            "data": serializer.data
        })

    @action(detail=True, methods=['post'], url_path='hod-approve')
    def hod_approve(self, request, pk=None):
        """Department HOD approves hostel leave -> Status becomes APPROVED (Leave Guaranteed)."""
        user = request.user
        role_name = getattr(getattr(user, 'role', None), 'role_name', '').upper()

        if role_name in ['ADMIN', 'ADMINISTRATOR'] and not getattr(user, 'is_superuser', False):
            return Response({
                "code": 403,
                "message": "Administrator account has view-only access to Hostel Leave Requests. Only Department HOD can give HOD Approval."
            }, status=status.HTTP_403_FORBIDDEN)

        instance = self.get_object()
        if instance.status != 'PENDING_HOD':
            return Response({
                "code": 400,
                "message": "Leave request must be approved by Hostel Warden before HOD approval."
            }, status=status.HTTP_400_BAD_REQUEST)

        remarks = request.data.get('hod_remarks', '') or request.data.get('remarks', '')
        instance.status = 'APPROVED'
        instance.hod_approved_by = user
        instance.hod_approved_at = datetime.now()
        instance.hod_remarks = remarks
        instance.updated_by = user
        instance.save()

        try:
            student_user = getattr(instance.student, 'user', None)
            if student_user:
                Notification.objects.create(
                    user=student_user,
                    sender=user,
                    title="Hostel Leave Approved & Guaranteed!",
                    message=f"Your hostel leave request for {instance.from_date} to {instance.to_date} has been approved by HOD. Your leave is guaranteed!",
                    notification_type='HOSTEL_LEAVE',
                    related_hostel_leave=instance
                )
        except Exception:
            pass

        self._broadcast_change(instance, 'hostel_leave_updated')

        serializer = self.get_serializer(instance)
        return Response({
            "code": 200,
            "message": "Leave request approved by HOD. Leave is guaranteed for the student!",
            "data": serializer.data
        })

    @action(detail=True, methods=['post'], url_path='hod-reject')
    def hod_reject(self, request, pk=None):
        """Department HOD rejects hostel leave."""
        user = request.user
        role_name = getattr(getattr(user, 'role', None), 'role_name', '').upper()

        if role_name in ['ADMIN', 'ADMINISTRATOR'] and not getattr(user, 'is_superuser', False):
            return Response({
                "code": 403,
                "message": "Administrator account has view-only access to Hostel Leave Requests."
            }, status=status.HTTP_403_FORBIDDEN)

        instance = self.get_object()
        if instance.status != 'PENDING_HOD':
            return Response({
                "code": 400,
                "message": f"Cannot perform HOD rejection on status '{instance.get_status_display()}'."
            }, status=status.HTTP_400_BAD_REQUEST)

        rejection_reason = request.data.get('rejection_reason', '') or request.data.get('remarks', '')
        if not rejection_reason:
            return Response({
                "code": 400,
                "message": "Rejection reason is required."
            }, status=status.HTTP_400_BAD_REQUEST)

        instance.status = 'REJECTED_HOD'
        instance.hod_approved_by = user
        instance.hod_approved_at = datetime.now()
        instance.hod_remarks = rejection_reason
        instance.rejection_reason = rejection_reason
        instance.updated_by = user
        instance.save()

        try:
            student_user = getattr(instance.student, 'user', None)
            if student_user:
                Notification.objects.create(
                    user=student_user,
                    sender=user,
                    title="Hostel Leave Rejected by HOD",
                    message=f"Your leave request for {instance.from_date} to {instance.to_date} was rejected by HOD. Reason: {rejection_reason}",
                    notification_type='HOSTEL_LEAVE',
                    related_hostel_leave=instance
                )
        except Exception:
            pass

        self._broadcast_change(instance, 'hostel_leave_updated')

        serializer = self.get_serializer(instance)
        return Response({
            "code": 200,
            "message": "Hostel leave request rejected by HOD.",
            "data": serializer.data
        })

    @action(detail=True, methods=['post'], url_path='cancel')
    def cancel(self, request, pk=None):
        """Student cancels their pending leave request."""
        instance = self.get_object()
        if instance.status not in ['PENDING_HOSTEL', 'PENDING_HOD']:
            return Response({
                "code": 400,
                "message": f"Cannot cancel a leave request with status '{instance.get_status_display()}'."
            }, status=status.HTTP_400_BAD_REQUEST)

        instance.status = 'CANCELLED'
        instance.updated_by = request.user if request.user.is_authenticated else None
        instance.save()

        self._broadcast_change(instance, 'hostel_leave_updated')

        serializer = self.get_serializer(instance)
        return Response({
            "code": 200,
            "message": "Hostel leave request cancelled.",
            "data": serializer.data
        })

