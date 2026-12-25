from django import forms
from django.core.exceptions import ValidationError

MAX_TEXT_LENGTH = 5000


class ConsultationForm(forms.Form):
    prescription = forms.CharField(
        max_length=MAX_TEXT_LENGTH,
        label="Prescription",
        widget=forms.Textarea(
            attrs={
                "rows": 7,
                "placeholder": "Medicine name, strength, dose, frequency and duration, e.g.\n1. Paracetamol 650 mg — 1 tablet every 6 hours for 3 days after food\n2. Cetirizine 10 mg — 1 tablet at night for 5 days",
            }
        ),
        help_text="Required. This is sent to the patient exactly as written.",
    )
    advice = forms.CharField(
        max_length=MAX_TEXT_LENGTH,
        required=False,
        label="Advice",
        widget=forms.Textarea(
            attrs={"rows": 4, "placeholder": "e.g. Drink plenty of fluids, rest for 2 days, steam inhalation twice daily."}
        ),
    )
    notes = forms.CharField(
        max_length=MAX_TEXT_LENGTH,
        required=False,
        label="Other notes",
        widget=forms.Textarea(
            attrs={"rows": 4, "placeholder": "e.g. Review after 5 days if fever persists. Reports reviewed today."}
        ),
    )

    def clean_prescription(self):
        value = (self.cleaned_data.get("prescription") or "").strip()
        if len(value) < 3:
            raise ValidationError("Please enter the prescription (medicines, dosage and duration).")
        return value

    def clean_advice(self):
        return (self.cleaned_data.get("advice") or "").strip()

    def clean_notes(self):
        return (self.cleaned_data.get("notes") or "").strip()
