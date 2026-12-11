import os

from django.core.management.base import BaseCommand

from applications.espacios.models import PertenenciaEspacio
from applications.espacios.services import espacio_para_familia
from applications.usuarios.models import Familia, Usuario


class Command(BaseCommand):
    help = "Crea el usuario administrador inicial si no existe."

    def handle(self, *args, **kwargs):
        email = os.getenv("ADMIN_EMAIL")
        nombre = os.getenv("ADMIN_NOMBRE", "Admin")
        apellido = os.getenv("ADMIN_APELLIDO", "")
        familia_nombre = os.getenv("FAMILIA_NOMBRE", "Mi Familia")

        if not email:
            self.stdout.write(
                self.style.WARNING("ADMIN_EMAIL no definido - saltando creacion de admin.")
            )
            return

        familia, creada = Familia.objects.get_or_create(nombre=familia_nombre)
        if creada:
            self.stdout.write(f'Familia "{familia_nombre}" creada.')

        espacio_familiar = espacio_para_familia(familia)

        usuario = Usuario.objects.filter(email__iexact=email).first()
        if usuario:
            changed = []
            if usuario.rol != 'ADMIN':
                usuario.rol = 'ADMIN'
                changed.append('rol=ADMIN')
            if not usuario.is_staff:
                usuario.is_staff = True
                changed.append('is_staff')
            if not usuario.is_superuser:
                usuario.is_superuser = True
                changed.append('is_superuser')
            if changed:
                usuario.save(update_fields=['rol', 'is_staff', 'is_superuser'])
                self.stdout.write(
                    self.style.SUCCESS(
                        f'Usuario {email} actualizado ({", ".join(changed)}) para operar '
                        f'respaldo PostgreSQL en /admin/ y en la app.'
                    )
                )
            else:
                self.stdout.write(f'Usuario {email} ya existe como admin staff/superuser.')
        else:
            usuario = Usuario.objects.create_user(
                username=email,
                email=email,
                password="no-se-usa",  # Firebase maneja la autenticacion
                firebase_uid="pendiente",  # Se actualiza en el primer login
                rol="ADMIN",
                first_name=nombre,
                last_name=apellido,
                is_staff=True,
                is_superuser=True,
            )
            self.stdout.write(
                self.style.SUCCESS(
                    f'Admin {nombre} ({email}) creado en espacio familiar "{familia_nombre}".'
                )
            )

        PertenenciaEspacio.objects.get_or_create(
            usuario=usuario,
            espacio=espacio_familiar,
            defaults={'rol': PertenenciaEspacio.ROL_ADMIN},
        )
