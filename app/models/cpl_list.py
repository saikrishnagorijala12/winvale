from sqlalchemy import (
    Column, Integer, Text, Numeric,
    TIMESTAMP, ForeignKey, text, Index
)
from app.models.base import Base, DB_SCHEMA, schema_fk
from sqlalchemy.orm import relationship

class CPLList(Base):
    __tablename__ = "cpl_list"
    __table_args__ = (
        Index("ix_cpl_list_client_id", "client_id"),
        {"schema": DB_SCHEMA},
    )

    cpl_id = Column(Integer, primary_key=True, autoincrement=True)

    client_id = Column(
        Integer,
        ForeignKey(schema_fk("client_profiles", "client_id"), ondelete="RESTRICT"),
        nullable=False
    )

    manufacturer_name = Column(Text)

    manufacturer_part_number = Column(Text, nullable=False)
    item_name = Column(Text)
    item_description = Column(Text)

    commercial_list_price = Column(Numeric(10, 2))
    origin_country = Column(Text)

    uploaded_by = Column(
        Integer,
        ForeignKey(schema_fk("users", "user_id"), ondelete="RESTRICT"),
        nullable=False
    )

    created_time = Column(
        TIMESTAMP(timezone=True),
        server_default=text("CURRENT_TIMESTAMP")
    )

    updated_time = Column(
        TIMESTAMP(timezone=True),
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=text("CURRENT_TIMESTAMP")
    )

    client = relationship("ClientProfile", back_populates="cpl_items")
    modification_actions = relationship(
    "ModificationAction",
    back_populates="cpl_item"
)
