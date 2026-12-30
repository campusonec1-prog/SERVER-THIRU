from rest_framework import viewsets, status, permissions
from rest_framework.decorators import action
from rest_framework.response import Response
from django.http import Http404
from rest_framework.exceptions import NotFound, NotAuthenticated, PermissionDenied
from django.db.models import Q
from common.caching import get_option_cache_version, invalidate_option_cache
from django.core.cache import cache
from institution.models import Regulation, Department, Semester
from .models import Subject, SharedNotes
from .serializers import SubjectSerializer, SharedNotesSerializer
from .permissions import SubjectPermission
import re

def parse_semester_number(raw_val):
    if raw_val is None or str(raw_val).strip() == "":
        return None
    val_str = str(raw_val).strip().upper()
    roman_map = {
        'I': 1, 'II': 2, 'III': 3, 'IV': 4, 'V': 5, 'VI': 6, 'VII': 7, 'VIII': 8,
        'IX': 9, 'X': 10
    }
    clean_sem = re.sub(r'^(?:SEMESTER|SEM|S)[\s\-_.:]*', '', val_str).strip()
    if clean_sem in roman_map:
        return roman_map[clean_sem]
    if val_str in roman_map:
        return roman_map[val_str]
    if clean_sem.isdigit():
        return int(clean_sem)
    digit_match = re.search(r'\d+', val_str)
    if digit_match:
        try:
            return int(digit_match.group(0))
        except (ValueError, TypeError):
            pass
    return None


class SubjectViewSet(viewsets.ModelViewSet):
    queryset = Subject.objects.select_related('department', 'regulation', 'semester', 'created_by', 'created_by__role', 'updated_by', 'updated_by__role').all().order_by('id')
    serializer_class = SubjectSerializer
    permission_classes = [SubjectPermission]

    def handle_exception(self, exc):
        if isinstance(exc, (Http404, NotFound)):
            return Response({
                "code": 404,
                "message": "Subject not found"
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

        # Standard DRF ValidationError handles status 400 automatically, but let's format it nicely if it has detail dict
        from rest_framework.exceptions import ValidationError
        if isinstance(exc, ValidationError):
            # Extract first error message
            errors = exc.detail
            first_msg = ""
            if isinstance(errors, dict):
                first_key = next(iter(errors))
                val = errors[first_key]
                if isinstance(val, list):
                    first_msg = f"{first_key}: {val[0]}"
                else:
                    first_msg = f"{first_key}: {val}"
            elif isinstance(errors, list):
                first_msg = errors[0]
            else:
                first_msg = str(errors)
            return Response({
                "code": 400,
                "message": first_msg
            }, status=status.HTTP_400_BAD_REQUEST)

        return super().handle_exception(exc)

    def perform_create(self, serializer):
        user = self.request.user if self.request.user and self.request.user.is_authenticated else None
        from users.models import User as StandardUser
        tracking_user = user if isinstance(user, StandardUser) else None
        instance = serializer.save(created_by=tracking_user, updated_by=tracking_user)
        invalidate_option_cache("Subject")
        self._broadcast_change(instance, 'subject_created')

    def perform_update(self, serializer):
        user = self.request.user if self.request.user and self.request.user.is_authenticated else None
        from users.models import User as StandardUser
        tracking_user = user if isinstance(user, StandardUser) else None
        instance = serializer.save(updated_by=tracking_user)
        invalidate_option_cache("Subject")
        self._broadcast_change(instance, 'subject_updated')

    def perform_destroy(self, instance):
        subject_id = instance.id
        instance.delete()
        invalidate_option_cache("Subject")
        self._broadcast_delete(subject_id)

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
                            'payload': SubjectSerializer(instance).data
                        }
                    }
                )
        except Exception:
            pass

    def _broadcast_delete(self, subject_id):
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
                            'event': 'subject_deleted',
                            'payload': {
                                'id': subject_id
                            }
                        }
                    }
                )
        except Exception:
            pass

    def list(self, request, *args, **kwargs):
        is_unpaginated = request.query_params.get('pagination') == 'false'
        cache_key = None

        if is_unpaginated and request.query_params.get('no_cache') != 'true':
            version = get_option_cache_version("Subject")
            cache_key = f"opt_cache:Subject:v{version}:{request.get_full_path()}"
            cached = cache.get(cache_key)
            if cached is not None:
                return Response(cached, status=status.HTTP_200_OK)

        queryset = self.get_queryset()
        
        # Filtering parameters
        dept_param = request.query_params.get('department_ids') or request.query_params.get('department_id') or request.query_params.get('department')
        regulation_id = request.query_params.get('regulation_id') or request.query_params.get('regulation')
        is_theory = request.query_params.get('is_theory')
        is_lab = request.query_params.get('is_lab')
        is_active = request.query_params.get('is_active')
        search = request.query_params.get('search')

        if dept_param:
            dept_id_list = [d.strip() for d in str(dept_param).split(',') if d.strip().isdigit()]
            if len(dept_id_list) > 1:
                queryset = queryset.filter(department_id__in=dept_id_list)
            elif len(dept_id_list) == 1:
                queryset = queryset.filter(department_id=dept_id_list[0])
        if regulation_id:
            queryset = queryset.filter(regulation_id=regulation_id)
        semester_val = request.query_params.get('semester_id') or request.query_params.get('semester_number') or request.query_params.get('semester')
        if semester_val and str(semester_val).isdigit():
            sem_int = int(semester_val)
            if sem_int <= 10:
                queryset = queryset.filter(Q(semester__semester_number=sem_int) | Q(semester_id=sem_int))
            else:
                queryset = queryset.filter(semester_id=sem_int)
        if is_theory:
            queryset = queryset.filter(is_theory=is_theory.lower() in ['true', 'yes', '1'])
        if is_lab:
            queryset = queryset.filter(is_lab=is_lab.lower() in ['true', 'yes', '1'])
        if is_active:
            queryset = queryset.filter(is_active=is_active.lower() in ['true', 'yes', '1'])
        if search:
            queryset = queryset.filter(
                Q(subject_code__icontains=search) |
                Q(subject_name__icontains=search)
            )


        if is_unpaginated:
            serializer = self.get_serializer(queryset, many=True)
            resp_dict = {
                "code": 200,
                "message": "Subjects listed successfully",
                "data": serializer.data
            }
            if cache_key:
                cache.set(cache_key, resp_dict, timeout=3600)
            return Response(resp_dict, status=status.HTTP_200_OK)

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            paginated_response = self.get_paginated_response(serializer.data)
            return Response({
                "code": 200,
                "message": "Subjects listed successfully",
                "data": paginated_response.data
            }, status=status.HTTP_200_OK)

        serializer = self.get_serializer(queryset, many=True)
        return Response({
            "code": 200,
            "message": "Subjects listed successfully",
            "data": serializer.data
        }, status=status.HTTP_200_OK)

    def retrieve(self, request, *args, **kwargs):
        response = super().retrieve(request, *args, **kwargs)
        return Response({
            "code": 200,
            "message": "Subject retrieved successfully",
            "data": response.data
        }, status=status.HTTP_200_OK)

    def create(self, request, *args, **kwargs):
        response = super().create(request, *args, **kwargs)
        return Response({
            "code": 201,
            "message": "Subject created successfully",
            "data": response.data
        }, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        response = super().update(request, *args, **kwargs)
        return Response({
            "code": 200,
            "message": "Subject updated successfully",
            "data": response.data
        }, status=status.HTTP_200_OK)

    def destroy(self, request, *args, **kwargs):
        super().destroy(request, *args, **kwargs)
        return Response({
            "code": 200,
            "message": "Subject deleted successfully"
        }, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='bulk-import')
    def bulk_import(self, request):
        from django.db import transaction
        from institution.models import Regulation, Department, Semester
        
        subjects_data = request.data.get('subjects', [])
        if not subjects_data:
            return Response({
                "code": 400,
                "message": "No subject data provided."
            }, status=status.HTTP_400_BAD_REQUEST)

        # Cache lookups
        regs_map = {r.regulation_code.upper(): r for r in Regulation.objects.all()}
        depts_code_map = {d.department_code.upper(): d for d in Department.objects.all()}
        depts_short_map = {d.short_name.upper(): d for d in Department.objects.all()}
        depts_name_map = {d.department_name.upper(): d for d in Department.objects.all()}
        
        seen_combinations = set()
        errors = []
        validated_subjects = []

        import re
        def is_non_subject_or_placeholder(text):
            if not text:
                return False
            clean = str(text).strip()
            if not clean:
                return False
            compact = re.sub(r'[\s\-_–—:./\\]+', '', clean.lower())
            prefixes = [
                'skilldevelopment', 'industryoriented', 'minorelective',
                'honourselective', 'honourselective', 'openelective',
                'programmeelective', 'programelective', 'professionalelective',
                'departmentelective', 'departmentalelective', 'genericelective',
                'freeelective', 'valueadded', 'auditcourse', 'mandatorycourse',
                'noncreditcourse', 'bridgecourse', 'employabilityenhancement',
                'eec', 'capstonedesign', 'capstoneproject', 'designproject',
                'selfstudy', 'onlinecourse', 'semester', 'regulation',
                'theory', 'practical', 'practicals', 'laboratory',
                'totalcredits', 'grandtotal'
            ]
            for p in prefixes:
                if compact == p:
                    return True
                if compact.startswith(p):
                    rest = compact[len(p):]
                    if re.match(r'^(course|courses|subject|subjects|level|phase|part|basket|group|[ivx\d]+)*$', rest, re.IGNORECASE):
                        return True
            return False

        for idx, s in enumerate(subjects_data):
            row_num = s.get('s_no', idx + 1)
            raw_code = s.get('subject_code')
            subject_code = str(raw_code).strip().upper() if raw_code is not None and str(raw_code).strip() != '' else None
            subject_name = str(s.get('subject_name', '')).strip()
            credits_raw = s.get('credits')
            regulation_raw = str(s.get('regulation', '')).strip().upper()
            department_raw = str(s.get('department', '')).strip().upper()
            semester_raw = s.get('semester')
            
            # Skip empty, section divider, banner, or placeholder elective rows
            if is_non_subject_or_placeholder(subject_name):
                continue
            if not subject_name and not subject_code and not regulation_raw and not department_raw:
                continue

            is_theory_raw = s.get('is_theory', True)
            is_lab_raw = s.get('is_lab', False)
            is_active_raw = s.get('is_active', True)

            row_errors = []

            if not subject_name:
                row_errors.append("Subject name is required.")

            # Validate credits
            try:
                credits_val = float(credits_raw) if credits_raw is not None and str(credits_raw).strip() != '' else 0.0
                if credits_val < 0:
                    row_errors.append("Credits cannot be negative.")
            except (ValueError, TypeError):
                row_errors.append(f"Invalid credits: '{credits_raw}'. Must be a valid number >= 0.")

            # Validate regulation
            regulation_obj = None
            if not regulation_raw:
                row_errors.append("Regulation code is required.")
            else:
                regulation_obj = regs_map.get(regulation_raw)
                if not regulation_obj:
                    row_errors.append(f"Regulation '{regulation_raw}' does not exist.")

            # Validate department
            department_obj = None
            if not department_raw:
                row_errors.append("Department is required.")
            else:
                department_obj = (
                    depts_code_map.get(department_raw) or 
                    depts_short_map.get(department_raw) or 
                    depts_name_map.get(department_raw)
                )
                if not department_obj:
                    row_errors.append(f"Department '{department_raw}' does not exist.")

            # Validate semester
            semester_obj = None
            semester_num = parse_semester_number(semester_raw)
            if semester_raw is None or str(semester_raw).strip() == "":
                row_errors.append("Semester is required.")
            elif semester_num is None or semester_num <= 0:
                row_errors.append(f"Invalid semester number: '{semester_raw}'. Must be an integer or Roman numeral (I, II, etc.).")
            else:
                if department_obj:
                    semester_obj = Semester.objects.filter(department=department_obj, semester_number=semester_num).first()
                    if not semester_obj:
                        row_errors.append(f"Semester '{semester_num}' is not configured for department '{department_raw}'.")
                else:
                    row_errors.append("Department must be valid to map semester.")


            # In-Sheet Deduplication: If the exact same subject appears multiple times in the uploaded sheet, skip redundant repetitions
            if regulation_obj and department_obj and semester_obj:
                code_norm = (subject_code or '').strip().upper()
                name_norm = (subject_name or '').strip().upper()
                comb_key = (code_norm, name_norm, regulation_obj.id, department_obj.id)
                if comb_key in seen_combinations:
                    continue
                seen_combinations.add(comb_key)

            # Handle booleans
            def parse_bool(val, default):
                if val is None or str(val).strip() == "":
                    return default
                val_str = str(val).strip().lower()
                if val_str in ('true', 'yes', 'y', '1'):
                    return True
                if val_str in ('false', 'no', 'n', '0'):
                    return False
                return default

            is_theory = parse_bool(is_theory_raw, True)
            is_lab = parse_bool(is_lab_raw, False)
            is_active = parse_bool(is_active_raw, True)

            if row_errors:
                errors.append({
                    "row": row_num,
                    "subject_code": subject_code or "Unknown",
                    "errors": row_errors
                })
            else:
                validated_subjects.append({
                    "subject_code": subject_code,
                    "subject_name": subject_name,
                    "credits": credits_val,
                    "regulation": regulation_obj,
                    "department": department_obj,
                    "semester": semester_obj,
                    "is_theory": is_theory,
                    "is_lab": is_lab,
                    "is_active": is_active
                })

        if errors:
            return Response({
                "code": 400,
                "message": "Validation failed for some rows.",
                "errors": errors
            }, status=status.HTTP_400_BAD_REQUEST)

        # Save Phase
        user = request.user if request.user and request.user.is_authenticated else None
        from users.models import User as StandardUser
        tracking_user = user if isinstance(user, StandardUser) else None

        created_subjects = []
        try:
            with transaction.atomic():
                for s_data in validated_subjects:
                    subject, created = Subject.objects.update_or_create(
                        subject_code=s_data["subject_code"],
                        subject_name=s_data["subject_name"],
                        regulation=s_data["regulation"],
                        department=s_data["department"],
                        semester=s_data["semester"],
                        defaults={
                            "credits": s_data["credits"],
                            "is_theory": s_data["is_theory"],
                            "is_lab": s_data["is_lab"],
                            "is_active": s_data["is_active"],
                            "updated_by": tracking_user,
                        }
                    )
                    if created and tracking_user:
                        subject.created_by = tracking_user
                        subject.save(update_fields=['created_by'])

                    created_subjects.append(subject)
                    
                    # Broadcast create event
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
                                        'event': 'subject_created',
                                        'payload': SubjectSerializer(subject).data
                                    }
                                }
                            )
                    except Exception:
                        pass
        except Exception as e:
            return Response({
                "code": 500,
                "message": f"Database save failed: {str(e)}"
            }, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return Response({
            "code": 201,
            "message": f"Successfully imported {len(created_subjects)} subjects."
        }, status=status.HTTP_201_CREATED)


def _resolve_student_academic_context(user):
    """
    Auto-detect a student's current semester (1..8) and regulation using Option A:
    1. Active ClassTimetable for the student's (department, batch, section).
    2. Fallback calculation from Batch start year + current date (Jun-Nov=Odd, Dec-May=Even).
    """
    from django.db.models import Q
    from django.utils import timezone
    from student.models import Student
    from timetable.models import ClassTimetable
    from institution.models import Regulation

    uname = str(getattr(user, 'username', '') or '').strip()
    umail = str(getattr(user, 'mail', '') or '').strip()
    stu = None
    if uname:
        stu = Student.objects.filter(
            Q(roll_number__iexact=uname) | Q(register_number__iexact=uname)
        ).select_related('department', 'batch', 'section').first()
    if not stu and umail:
        stu = Student.objects.filter(email__iexact=umail).select_related('department', 'batch', 'section').first()
    if not stu:
        return None, None, None

    current_sem = None
    stu_reg = None

    # 1. Check active ClassTimetable for this student's class
    if stu.department_id and stu.batch_id:
        tt_q = ClassTimetable.objects.filter(
            department_id=stu.department_id,
            batch_id=stu.batch_id,
        )
        if stu.section_id:
            tt_q = tt_q.filter(section_id=stu.section_id)
        tt = tt_q.select_related('semester', 'academic_year', 'subject__regulation').order_by(
            '-academic_year__is_active', '-semester__semester_number'
        ).first()
        if tt:
            if tt.semester:
                current_sem = tt.semester.semester_number
            if tt.subject and tt.subject.regulation:
                stu_reg = tt.subject.regulation

    # 2. Fallback: calculate current semester from Batch start year & current date
    batch_start_year = None
    if stu.batch and stu.batch.batch:
        m = re.search(r'(\d{4})', str(stu.batch.batch))
        if m:
            batch_start_year = int(m.group(1))

    if current_sem is None and batch_start_year:
        today = timezone.localdate()
        acad_yr_idx = (today.year - batch_start_year) if today.month >= 6 else ((today.year - 1) - batch_start_year)
        is_odd = (6 <= today.month <= 11)
        calc_sem = acad_yr_idx * 2 + (1 if is_odd else 2)
        current_sem = max(1, min(8, calc_sem))

    # 3. Resolve Regulation if not already found from ClassTimetable
    if stu_reg is None and batch_start_year:
        stu_reg = Regulation.objects.filter(
            is_active=True, effective_from_year__lte=batch_start_year
        ).order_by('-effective_from_year').first()
    if stu_reg is None:
        stu_reg = Regulation.objects.filter(is_active=True).order_by('-effective_from_year').first()

    return stu, current_sem, stu_reg


class SharedNotesViewSet(viewsets.ModelViewSet):
    queryset = SharedNotes.objects.select_related(
        'department', 'regulation', 'batch', 'semester', 'section', 'subject', 'subject__regulation',
        'uploaded_by', 'created_by', 'created_by__role', 'updated_by', 'updated_by__role'
    ).all().order_by('-created_at')
    serializer_class = SharedNotesSerializer
    permission_classes = [permissions.IsAuthenticated]

    def list(self, request, *args, **kwargs):
        queryset = self.get_queryset()
        user = request.user

        # Scope visibility: Faculty sees ONLY their own uploaded notes; Admin/HOD/Principal/Student sees scoped notes
        role_obj = getattr(user, 'role', None)
        role_name = getattr(role_obj, 'role_name', None) or getattr(role_obj, 'name', None) or str(role_obj or '')
        role_str = str(role_name).upper().replace(' ', '_')

        is_admin_or_hod_or_student = (
            getattr(user, 'is_superuser', False) or 
            getattr(user, 'is_staff', False) or 
            role_str in ['ADMIN', 'ADMINISTRATOR', 'SUPERADMIN', 'HOD', 'PRINCIPAL', 'VICE_PRINCIPAL', 'STUDENT']
        )

        if not is_admin_or_hod_or_student:
            queryset = queryset.filter(uploaded_by=user)

        student_current_sem = None
        if role_str == 'STUDENT':
            stu, current_sem, stu_reg = _resolve_student_academic_context(user)
            if stu:
                if stu.department_id:
                    queryset = queryset.filter(department_id=stu.department_id)
                if current_sem:
                    student_current_sem = current_sem
                    queryset = queryset.filter(semester__semester_number__lte=current_sem)
                if stu_reg:
                    queryset = queryset.filter(
                        Q(regulation=stu_reg) |
                        Q(regulation__isnull=True, subject__regulation=stu_reg) |
                        Q(regulation__isnull=True, subject__regulation__isnull=True)
                    )
                if stu.batch_id:
                    queryset = queryset.filter(Q(batch_id=stu.batch_id) | Q(batch__isnull=True))
                if stu.section_id:
                    queryset = queryset.filter(Q(section_id=stu.section_id) | Q(section__isnull=True))

        department_id = request.query_params.get('department_id')
        regulation_id = request.query_params.get('regulation_id')
        batch_id = request.query_params.get('batch_id')
        semester_param = request.query_params.get('semester_id') or request.query_params.get('semester') or request.query_params.get('semester_number')
        section_id = request.query_params.get('section_id')
        subject_id = request.query_params.get('subject_id')
        folder_name = request.query_params.get('folder_name')
        search = request.query_params.get('search')

        if department_id:
            queryset = queryset.filter(department_id=department_id)
        if regulation_id:
            queryset = queryset.filter(Q(regulation_id=regulation_id) | Q(regulation__isnull=True, subject__regulation_id=regulation_id))
        if batch_id and role_str != 'STUDENT':
            queryset = queryset.filter(Q(batch_id=batch_id) | Q(batch__isnull=True))
        if semester_param:
            if str(semester_param).isdigit():
                queryset = queryset.filter(Q(semester_id=semester_param) | Q(semester__semester_number=int(semester_param)))
            else:
                queryset = queryset.filter(semester_id=semester_param)

        if section_id and role_str != 'STUDENT':
            queryset = queryset.filter(Q(section_id=section_id) | Q(section__isnull=True))
        if subject_id:
            queryset = queryset.filter(subject_id=subject_id)
        if folder_name:
            queryset = queryset.filter(folder_name__iexact=folder_name)
        if search:
            from django.db.models import Q
            queryset = queryset.filter(
                Q(file_name__icontains=search) |
                Q(folder_name__icontains=search) |
                Q(title__icontains=search) |
                Q(subject__subject_code__icontains=search) |
                Q(subject__subject_name__icontains=search)
            )

        page = self.paginate_queryset(queryset)
        if page is not None:
            serializer = self.get_serializer(page, many=True)
            paginated_response = self.get_paginated_response(serializer.data)
            return Response({
                "code": 200,
                "message": "Shared notes retrieved successfully",
                "data": paginated_response.data
            }, status=status.HTTP_200_OK)

        serializer = self.get_serializer(queryset, many=True)
        resp_payload = {
            "code": 200,
            "message": "Shared notes retrieved successfully",
            "data": serializer.data
        }
        if student_current_sem is not None:
            resp_payload["current_semester"] = student_current_sem
        return Response(resp_payload, status=status.HTTP_200_OK)

    @action(detail=False, methods=['post'], url_path='upload')
    def upload(self, request):
        user = request.user
        if not user or not user.is_authenticated:
            return Response({"code": 401, "message": "Authentication required."}, status=status.HTTP_401_UNAUTHORIZED)
        
        # Check permissions: HOD, Faculty, Admin, Superadmin
        role_obj = getattr(user, 'role', None)
        role_name = getattr(role_obj, 'role_name', None) or getattr(role_obj, 'name', None) or str(role_obj or '')
        role_str = str(role_name).upper().replace(' ', '_')
        allowed_roles = ['HOD', 'FACULTY', 'TEACHER', 'ADMIN', 'ADMINISTRATOR', 'SUPERADMIN', 'PRINCIPAL', 'VICE_PRINCIPAL']
        
        is_allowed = (
            getattr(user, 'is_superuser', False) or 
            getattr(user, 'is_staff', False) or 
            role_str in allowed_roles or 
            'FACULTY' in role_str or 
            'HOD' in role_str or 
            'TEACHER' in role_str
        )
        if not is_allowed:
            return Response({
                "code": 403,
                "message": f"Only HOD and Faculty are allowed to upload notes (your role: '{role_name}')."
            }, status=status.HTTP_403_FORBIDDEN)

        department_id = request.data.get('department_id')
        regulation_id = request.data.get('regulation_id')
        batch_id = request.data.get('batch_id')
        semester_id = request.data.get('semester_id')
        section_id = request.data.get('section_id')
        subject_id = request.data.get('subject_id')
        folder_name = (request.data.get('folder_name') or 'Unit 1').strip()
        title = (request.data.get('title') or '').strip()

        if not (department_id and regulation_id and semester_id and subject_id):
            return Response({
                "code": 400,
                "message": "Department, Regulation, Semester, and Subject are required fields."
            }, status=status.HTTP_400_BAD_REQUEST)

        files = request.FILES.getlist('files')
        if not files:
            single_file = request.FILES.get('file')
            if single_file:
                files = [single_file]

        if not files:
            return Response({"code": 400, "message": "No document files provided for upload."}, status=status.HTTP_400_BAD_REQUEST)

        # Requirement 1: Maximum of 5 files in one request
        if len(files) > 5:
            return Response({
                "code": 400,
                "message": "You can upload a maximum of 5 files per request."
            }, status=status.HTTP_400_BAD_REQUEST)

        # Allowed extensions
        allowed_extensions = ['.pdf', '.docx', '.doc', '.xlsx', '.xls', '.pptx', '.ppt']
        forbidden_image_extensions = ['.jpg', '.jpeg', '.png', '.gif', '.bmp', '.webp', '.svg', '.tiff']

        import os
        # Validate each file
        for f in files:
            ext = os.path.splitext(f.name)[1].lower()
            if ext in forbidden_image_extensions:
                return Response({
                    "code": 400,
                    "message": f"Image files are not allowed: '{f.name}'."
                }, status=status.HTTP_400_BAD_REQUEST)
            
            if ext not in allowed_extensions:
                return Response({
                    "code": 400,
                    "message": f"Unsupported file type for '{f.name}'. Only PDF, DOCX, XLSX, PPTX files are allowed."
                }, status=status.HTTP_400_BAD_REQUEST)

            # Requirement 2: Size under 50MB
            if f.size > 50 * 1024 * 1024:
                return Response({
                    "code": 400,
                    "message": f"File '{f.name}' exceeds the 50MB limit."
                }, status=status.HTTP_400_BAD_REQUEST)

        # Upload files to Cloudflare R2
        from common.r2 import upload_file_to_r2
        from subject.models import Subject, SharedNotes
        from institution.models import Department, Batch, Semester, Section, Regulation

        try:
            dept_obj = Department.objects.get(id=department_id)
            reg_obj = Regulation.objects.get(id=regulation_id)
            sem_obj = Semester.objects.get(id=semester_id)
            sub_obj = Subject.objects.get(id=subject_id)
            batch_obj = Batch.objects.get(id=batch_id) if batch_id else None
            sec_obj = Section.objects.get(id=section_id) if section_id else None
        except Exception as e:
            return Response({"code": 400, "message": f"Invalid reference IDs: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)

        created_notes = []
        for f in files:
            ext = os.path.splitext(f.name)[1].lower().lstrip('.')
            folder_path = f"notes/{sub_obj.subject_code}/{folder_name}".replace(' ', '_')
            public_url = upload_file_to_r2(f, folder_name=folder_path)

            note = SharedNotes.objects.create(
                department=dept_obj,
                regulation=reg_obj,
                batch=batch_obj,
                semester=sem_obj,
                section=sec_obj,
                subject=sub_obj,
                folder_name=folder_name,
                title=title or f.name,
                file_name=f.name,
                file_url=public_url,
                file_size=f.size,
                file_type=ext,
                uploaded_by=user
            )
            created_notes.append(note)

            # Broadcast WebSocket event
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
                                'event': 'shared_note_created',
                                'payload': SharedNotesSerializer(note).data
                            }
                        }
                    )
            except Exception:
                pass

        return Response({
            "code": 201,
            "message": f"Successfully uploaded and shared {len(created_notes)} note file(s).",
            "data": SharedNotesSerializer(created_notes, many=True).data
        }, status=status.HTTP_201_CREATED)

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        user = request.user
        
        role_obj = getattr(user, 'role', None)
        role_name = getattr(role_obj, 'role_name', None) or getattr(role_obj, 'name', None) or str(role_obj or '')
        role_str = str(role_name).upper().replace(' ', '_')
        is_admin_or_hod = getattr(user, 'is_superuser', False) or getattr(user, 'is_staff', False) or any(r in role_str for r in ['HOD', 'ADMIN', 'ADMINISTRATOR', 'SUPERADMIN', 'PRINCIPAL'])
        is_owner = instance.uploaded_by_id == user.id

        if not (is_admin_or_hod or is_owner):
            return Response({"code": 403, "message": "You can only delete notes uploaded by yourself."}, status=status.HTTP_403_FORBIDDEN)

        from common.r2 import delete_file_from_r2
        delete_file_from_r2(instance.file_url)

        note_id = instance.id
        instance.delete()

        # Broadcast WebSocket event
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
                            'event': 'shared_note_deleted',
                            'payload': {'id': note_id}
                        }
                    }
                )
        except Exception:
            pass

        return Response({"code": 200, "message": "Shared note deleted successfully."}, status=status.HTTP_200_OK)

    @action(detail=False, methods=['get'], url_path='folders')
    def folders(self, request):
        user = request.user
        subject_id = request.query_params.get('subject_id')
        from subject.models import SharedNotes
        queryset = SharedNotes.objects.all()

        role_obj = getattr(user, 'role', None)
        role_name = getattr(role_obj, 'role_name', None) or getattr(role_obj, 'name', None) or str(role_obj or '')
        role_str = str(role_name).upper().replace(' ', '_')
        is_admin_or_hod_or_student = (
            getattr(user, 'is_superuser', False) or 
            getattr(user, 'is_staff', False) or 
            role_str in ['ADMIN', 'ADMINISTRATOR', 'SUPERADMIN', 'HOD', 'PRINCIPAL', 'VICE_PRINCIPAL', 'STUDENT']
        )
        if not is_admin_or_hod_or_student:
            queryset = queryset.filter(uploaded_by=user)

        if subject_id:
            queryset = queryset.filter(subject_id=subject_id)
        folders_list = queryset.values_list('folder_name', flat=True).distinct()
        
        defaults = ['Unit 1', 'Unit 2', 'Unit 3', 'Unit 4', 'Unit 5', 'Question Bank', 'Lab Manual', 'Reference Notes']
        combined = list(dict.fromkeys(list(folders_list) + defaults))
        
        return Response({"code": 200, "data": combined}, status=status.HTTP_200_OK)

