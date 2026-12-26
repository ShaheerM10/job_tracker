from django import forms
from .models import JobApplication


class JobApplicationForm(forms.ModelForm):
    class Meta:
        model = JobApplication
        fields = ['job_title', 'company', 'location', 'salary_range', 'employment_type',
                  'job_link', 'description', 'resume', 'status', 'applied_date', 'notes']
        widgets = {
            'job_title':       forms.TextInput(attrs={'placeholder': 'Software Engineer', 'class': 'form-input'}),
            'company':         forms.TextInput(attrs={'placeholder': 'Company name', 'class': 'form-input'}),
            'location':        forms.TextInput(attrs={'placeholder': 'New York, NY or Remote', 'class': 'form-input'}),
            'salary_range':    forms.TextInput(attrs={'placeholder': '$120k to $150k', 'class': 'form-input'}),
            'employment_type': forms.Select(attrs={'class': 'form-select'}),
            'job_link':        forms.URLInput(attrs={'placeholder': 'https://...', 'class': 'form-input'}),
            'description':     forms.Textarea(attrs={'rows': 8, 'placeholder': 'Paste it here so you still have it when the posting closes', 'class': 'form-textarea'}),
            'notes':           forms.Textarea(attrs={'rows': 3, 'placeholder': 'Recruiter name, follow-up dates, questions to ask', 'class': 'form-textarea'}),
            'status':          forms.Select(attrs={'class': 'form-select'}),
            'resume':          forms.FileInput(attrs={'class': 'form-file', 'accept': '.pdf,.doc,.docx'}),
            'applied_date':    forms.DateInput(attrs={'type': 'date', 'class': 'form-input'}),
        }
