from flask_wtf import FlaskForm
from wtforms import SelectField, validators

from ...servers_config import DATABASE_SCHEMAS


class ServerForm(FlaskForm):
    database_schema = SelectField(
        "Схема базы данных", choices=DATABASE_SCHEMAS, validators=[validators.InputRequired()],
    )
