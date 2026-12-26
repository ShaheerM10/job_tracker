from django import template

register = template.Library()


@register.filter
def tint(name):
    """A steady colour (0-5) for a company, used when it has no logo."""
    return sum(ord(c) for c in name or '') % 6
