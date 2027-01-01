"""Jobs kept to apply to later."""
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import logos, mail
from .apply_links import clean_link
from .models import JobApplication, Resume, SavedJob, TailoredResume

KEPT = 500
FIELDS = ('job_title', 'company', 'location', 'salary_range', 'employment_type', 'experience')


def names(user):
    """What Find jobs needs to fill in the bookmarks: each saved job's link, or its id if it has none."""
    return [link or job_id for link, job_id in SavedJob.objects.filter(user=user).values_list('job_link', 'job_id')]


def settle(user):
    """Let go of saved jobs that have since been applied to, such as ones found in a confirmation email."""
    kept = list(SavedJob.objects.filter(user=user))
    if not kept:
        return
    links, sent = set(), {}
    for link, title, company, day in JobApplication.objects.filter(user=user).values_list('job_link', 'job_title', 'company', 'applied_date'):
        links.add(clean_link(link))
        name = (title.lower(), company.lower())
        sent[name] = max(day, sent.get(name, day))
    links.discard('')
    done = [s.pk for s in kept if s.job_link in links or sent.get((s.job_title.lower(), s.company.lower()), timezone.localdate(s.saved_at) - timedelta(days=1)) >= timezone.localdate(s.saved_at)]
    SavedJob.objects.filter(pk__in=done).delete()


@login_required
@require_POST
def toggle(request):
    """Save a job from Find jobs, or let it go. Saving again fills in what was missing."""
    from .views import _job_key
    link, job_id = clean_link(request.POST.get('job_link')), request.POST.get('id', '').strip()[:200]
    key = _job_key(link, job_id)
    if not key:
        return JsonResponse({'error': 'No job given.'}, status=400)
    mine = SavedJob.objects.filter(user=request.user)
    if request.POST.get('on') != '1':
        mine.filter(key=key).delete()
        return JsonResponse({'saved': False})
    fields = {n: request.POST.get(n, '').strip()[:SavedJob._meta.get_field(n).max_length] for n in FIELDS}
    if not fields['job_title'] or not fields['company'] or len(link) > 1000:
        return JsonResponse({'error': 'This job could not be saved.'}, status=400)
    if mine.count() >= KEPT and not mine.filter(key=key).exists():
        return JsonResponse({'error': f'You can save {KEPT} jobs. Remove some first.'}, status=400)
    SavedJob.objects.update_or_create(user=request.user, key=key, defaults={
        **fields, 'job_link': link, 'job_id': job_id, 'description': request.POST.get('description', '').replace('\x00', '')[:60000]})
    return JsonResponse({'saved': True})


@login_required
def saved_jobs(request):
    """The list of saved jobs beside the open one."""
    mine = SavedJob.objects.filter(user=request.user)
    if request.method == 'POST':
        pk = request.POST.get('job', '')
        job = get_object_or_404(mine, pk=pk if pk.isdecimal() else 0)
        if request.POST.get('action') == 'applied':
            return redirect('application_detail', pk=_applied(request, job).pk)
        job.delete()
        messages.success(request, f'{job.job_title} was removed.')
        return redirect('saved_jobs')
    settle(request.user)
    logos.run_in_background()
    jobs, wanted = list(mine), request.GET.get('job', '')
    picked = next((j for j in jobs if str(j.pk) == wanted), None)
    shown = picked or (jobs[0] if jobs else None)
    return render(request, 'jobs/saved.html', {
        'jobs': jobs, 'shown': shown, 'picked': bool(picked),
        'click': {n: getattr(shown, n) for n in (*FIELDS, 'job_link')} if shown else {}})


def _applied(request, job):
    """Turn a saved job into an application, with the resume for it."""
    from .views import _attach_resume, _tracked
    app = _tracked(request.user).filter(job_link=job.job_link).first() if job.job_link else None
    if app:
        messages.success(request, 'You already track this job.')
    else:
        kind = job.employment_type if job.employment_type in dict(JobApplication.EMPLOYMENT_TYPE_CHOICES) else ''
        app = JobApplication.objects.create(
            user=request.user, job_title=job.job_title, company=job.company, location=job.location, salary_range=job.salary_range,
            employment_type=kind, job_link=job.job_link, description=job.description, applied_date=timezone.localdate())
        source = TailoredResume.objects.filter(user=request.user, job_key=job.key).first() or Resume.main(request.user)
        attached = _attach_resume(app, source)
        mail.merge(app)
        messages.success(request, f'Moved to Applications with {source.filename}.' if attached else 'Moved to Applications.')
    job.delete()
    return app
