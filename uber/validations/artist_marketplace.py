from datetime import date
from wtforms import validators
from wtforms.validators import ValidationError, StopValidation

from uber.config import c
from uber.forms.artist_marketplace import *
from uber.model_checks import validation
from uber.utils import localized_now
from uber.validations import badge_num_has_badge


ArtistAlleyForm.field_validation.required_fields = {
    'badge_num': "Please enter a badge number.",
    'days': "Please select at least one day this artist vended.",
}


ArtistAlleyForm.field_validation.validations['tax_number']['pattern_match'] = validators.Regexp(
    "^[0-9-]*$", message="Please use only numbers and hyphens for the artist's IBT number.")


@ArtistAlleyForm.field_validation('badge_num')
def badge_num_badge(form, field):
    if not field.data:
        return

    try:
        badge_num_has_badge(field.data)
    except ValidationError as e:
        raise e


ArtistMarketplaceForm.field_validation.required_fields = {
    'name': "Please enter your business or fandom name.",
    'email_address': ("Please enter an email address.", 'copy_email', lambda x: not x.data),
    'tax_number': "Please enter your Illinois Business Tax number.",
    'terms_accepted': "You must agree to the Artist Marketplace rules to continue.",
}

ArtistMarketplaceForm.field_validation.validations['email_address']['optional'] = validators.Optional()
ArtistMarketplaceForm.field_validation.validations['tax_number']['pattern_match'] = validators.Regexp(
    "^[0-9-]*$", message="Please use only numbers and hyphens for your IBT number.")


AdminArtistMarketplaceForm.field_validation.required_fields['attendee_id'] = "You must select an attendee for this marketplace application."


@AdminArtistMarketplaceForm.field_validation('overridden_price')
def is_unset_or_number(form, field):
    if not field.data:
        return
    
    try:
        price = int(field.data)
    except ValueError:
        raise ValidationError("Application fee must be a number, or left blank.")
    if price < 0:
        raise ValidationError("Application fee must be a number that is 0 or higher, or left blank.")